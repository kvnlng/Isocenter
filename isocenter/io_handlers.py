"""IO Handlers for Isocenter.

This module provides classes for:

- DicomStore: The central catalog of DICOM objects.
- DicomImporter: Parallel file ingestion.
- DicomExporter: Writing DICOM files to disk.
- SidecarPixelLoader: Lazy loading of pixel data.
- SidecarWaveformLoader: Lazy loading of waveform samples.
"""

# Which log lines in this module are contract: a log line is contract
# exactly when it is the only channel that carries its fact to somebody
# who can act on it. Where a return value, an audit row, a report section
# or a raised exception carries the same fact, the log line is a rendering
# of that fact, and tests do not pin its wording. Five operator-facing
# lines here are such renderings, each with another channel carrying the
# same fact:
#
# - "Skipping N already imported files" in `DicomImporter` --
#   `IngestSummary.skipped`, set from the same count on both paths that
#   return it.
# - the per-file superseded-source warning and its "suppressing further"
#   throttle -- a per-file WARNING audit row written unconditionally
#   outside the throttle, and section 4 of the report.
# - the per-instance scan-gap warning -- the `SCAN_GAP` audit row written
#   two lines below it, surfaced through `get_audit_scan_gaps`,
#   `ComplianceReport.scan_gaps` and report section 3.2.
# - the worker's "ERROR: Export failed" line on stderr -- the
#   `ExportOutcome` returned on the next line, which becomes
#   `ExportSummary.failures`, an ERROR audit row, and a `RuntimeError` on
#   the `write_tree` path.
# - the ERROR-level line in `_report_export_failures` -- the `failures`
#   list the same loop returns, plus an ERROR audit row carrying a
#   byte-identical detail string.
#
# A mutation probe reporting one of these five as SURVIVED is reporting a
# rendering, not a gap. Do not delete or silence them either: they are
# what an operator watching a terminal sees.

import concurrent.futures
import contextlib
import copy
import dataclasses
import os
import pickle
import sys
import hashlib
import threading
import numbers
import struct
from decimal import Decimal
from fractions import Fraction
from math import ceil, isfinite
from io import BytesIO
from typing import List, Dict, Any, Optional, Tuple, Iterable, Mapping, NamedTuple, FrozenSet, Union
from datetime import datetime, date
from dataclasses import dataclass, field
from concurrent.futures.process import BrokenProcessPool

import pydicom
import numpy as np
# Unguarded, at module scope: `imagecodecs>=2026.11.11` is a declared
# dependency (`install_requires`) and drives both the decode side in
# `imagecodecs_handler.py` and the JPEG 2000 encode here. Do not wrap it
# in `try/except ImportError`: a guarded import whose absence turns into
# `Compression failed` hides a missing dependency behind a failed write.
#
# The encoder is bound as a module-level name rather than reached as
# `imagecodecs.jpeg2k_encode` at each call, and that is not style.
# `imagecodecs` resolves its codecs through a module-level `__getattr__`
# that delegates back to itself, so `mock.patch` on the attribute leaves
# the module recursing (`RecursionError: maximum recursion depth
# exceeded`) once the patch is undone. A name in *this* module is patchable
# without reaching into a third-party module's lazy loader at all. The
# module import stays for `__version__`, which the refusal message quotes.
import imagecodecs
from imagecodecs import jpeg2k_encode
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.pixels import get_decoder
from pydicom.pixels.decoders.base import DecodeRunner
from pydicom.uid import ExplicitVRLittleEndian, JPEG2000Lossless
from pydicom.tag import Tag
from pydicom.datadict import dictionary_VR
try:
    from pydicom.encapsulate import encapsulate
except ImportError:
    from pydicom.encaps import encapsulate
from pydicom.encaps import (generate_frames, parse_basic_offsets,
                            parse_fragments)
from pydicom.multival import MultiValue
from pydicom.valuerep import format_number_as_ds, validate_value
from pydicom.sequence import Sequence
from pydicom.dataset import Dataset
from pydicom.charset import default_encoding
from pydicom.dataelem import DataElement
from pydicom.filebase import DicomBytesIO
from pydicom.filereader import read_sequence
from pydicom.filewriter import (AMBIGUOUS_VR, write_sequence,
                                correct_ambiguous_vr_element,
                                write_data_element)
from pydicom.dataelem import RawDataElement, convert_raw_data_element
from pydicom.valuerep import EXPLICIT_VR_LENGTH_16
from pydicom.values import convert_numbers

from .entities import (Patient, Study, Series, Instance, Equipment, DicomItem,
                       resolve_item_path, NO_PATIENT_ID_PREFIX,
                       is_synthetic_patient_id, exported_patient_id,
                       iter_item_tree, PhiStatus, _python_value,
                       _one_tag_of, _holds_a_pixel_element,
                       _pixels_are_elsewhere, pixels_elsewhere_words)
from . import entities
from .uids import generated_uid
from .reversibility import ReversibilityService
from .logger import (describe_exception, describe_exception_without_paths,
                     get_logger, printable, _type_and_reason)
from .pixel_geometry import (
    FLOAT_DTYPE_BY_ELEMENT,
    SIDECAR_DTYPE_NAMES,
    GeometryEvidence,
    PIXEL_DTYPE_ATTR,
    PLANAR_INFERRED_ATTR,
    PLANAR_OVERRIDDEN_ATTR,
    TAG_DOUBLE_FLOAT_PIXEL_DATA,
    TAG_FLOAT_PIXEL_DATA,
    _CS_UPPER,
    _cs_spelling,
    _cs_unencodable,
    declared_int,
    resolve_photometric_interpretation,
    resolve_pixel_geometry,
)
from .blob_kind import serialize_blob_kind
from .imagecodecs_handler import (J2K_SYNTAXES, JPEGLS_SYNTAXES,
                                  PYDICOM_NOT_ASKED, PYDICOM_NOT_ASKED_CUT,
                                  T81_SYNTAXES,
                                  HEADER_REFUSED,
                                  _header_refusal,
                                  _j2k_irreversible,
                                  _jpeg_frame_type, _sign_extend,
                                  _jpegls_near, _stream_precision,
                                  colour_conversion, convert_colour,
                                  declared_frame_count,
                                  decode_declared_frames, extended_offsets,
                                  frame_precisions,
                                  frame_count_mismatch_words,
                                  has_a_dct_frame_without_eoi,
                                  has_a_jpeg_ls_frame_without_eoi,
                                  has_a_point_transform,
                                  native_trailing_words,
                                  offset_table_frame_count,
                                  read_one_per_fragment,
                                  refusal_before_decode,
                                  validate_without_the_table)
from . import parallel as _parallel
from .parallel import (run_parallel, _resolve_strategy,
                       new_spawn_process_pool, resolve_task_timeout,
                       stop_process_pool, _RanPastTheBound,
                       _TaskDidNotFinish, _TaskEndedItsWorker, _TaskNotDone,
                       _TaskNotRun)
from .validation import IODValidator
from .sidecar import SidecarManager
from .waveform import filter_dangling_annotation_refs


from .store import DicomStore
from .config_manager import ConfigLoader


#: Binary elements that `populate_attrs` skips but that are *not* lost --
#: each is extracted and written to the sidecar elsewhere. They must stay
#: out of the DATA_LOSS report or every ingest files a loss that did not
#: happen. Consult it through `_is_routed`, not `tag in
#: _ROUTED_BINARY_TAGS`: for (7fe0,0010) the depth matters too.
_ROUTED_BINARY_TAGS = frozenset({
    Tag(0x7fe0, 0x0010),   # Pixel Data
    Tag(0x5400, 0x1010),   # Waveform Data
})

#: The Item tag (FFFE,E000) as it appears on the wire, little endian.
#: A private element that pydicom resolved to `UN` and whose value
#: starts with these four bytes may be a sequence whose VR the transfer
#: syntax did not carry. Four bytes is a weak signal on its own
#: -- any vendor blob may begin with them by chance -- so it only
#: selects candidates for `_sequence_from_un_bytes`, which proves or
#: refuses each one.
_ITEM_TAG_LE = b"\xfe\xff\x00\xe0"

#: Tags whose routing depends on where in the instance they sit: routed
#: at the top level only. `ingest_worker` finds Pixel Data with
#: `if "PixelData" in ds` -- a top-level lookup -- so the copy inside an
#: Icon Image Sequence item is not routed by this rule; it is carried
#: through `populate_attrs`' `nested` list and a blob kind that names the
#: item (`serialize_blob_kind`), or reported as lost.
#:
#: (5400,1010) is deliberately absent. Waveform Data is *never* at the
#: top level -- it lives inside Waveform Sequence items -- so a depth
#: rule would report the one group that is routed. Which of several
#: multiplex groups was kept is an index question, not a depth question,
#: and the discarded ones are reported from the group count.
_ROOT_ONLY_ROUTED_TAGS = frozenset({
    Tag(0x7fe0, 0x0010),   # Pixel Data
})

#: The float pixel elements. Routed the same way Pixel Data is:
#: `ingest_worker` extracts the array and writes it to the sidecar, and
#: `_export_instance_worker` writes it back under its own tag. Reporting
#: them at ingest would file a `DATA_LOSS` row reading "not in the
#: exported data" about an element that is in the exported data.
#:
#: Two conditions, both applied in `_is_routed`. Top level only, because
#: the extraction reads the top level. And only when the instance has no
#: Pixel Data of its own: `ingest_worker`'s arms are `if "PixelData" ...
#: elif` the float pair, so on a file carrying both -- which PS3.5
#: Section 8.2 forbids, but malformed input exists -- Pixel Data is what
#: reaches the sidecar and the float half is genuinely lost.
#:
#: A nested (7fe0,0010) is carried (`_NESTED_PIXEL_DATA_TAG`,
#: `serialize_blob_kind`); the nested *float* pair deliberately is not:
#: the grammar spells it (`pixels:0040,0555/0/7fe0,0008`) but the shape is
#: unreachable from a conformant file, the float elements being top-level
#: Image Pixel Module members with no macro that nests them. So
#: `_is_routed` reports a nested float element as lost. Do not widen the
#: carriage by depth alone; the carriage is keyed on the tag.
_FLOAT_PIXEL_TAGS = frozenset({
    Tag(0x7fe0, 0x0008),   # Float Pixel Data
    Tag(0x7fe0, 0x0009),   # Double Float Pixel Data
})

#: The one nested element whose bytes are carried. Named rather than
#: written inline because three places have to agree about it: the
#: collector in `populate_attrs`, the decode in `ingest_worker`, and the
#: terminal tag of the blob kind those two produce.
_NESTED_PIXEL_DATA_TAG = Tag(0x7fe0, 0x0010)

#: The transfer syntaxes a nested icon may be decoded from.
#:
#: **An allow-list, not a list of the lossy ones, and that direction is the
#: whole point.** A deny-list has to be complete to be safe, and it is
#: wrong the moment the standard adds a syntax -- silently, in the
#: direction that ships pixels. This list is wrong in the direction that
#: files a `DATA_LOSS` row, which is a reported non-carriage rather than a
#: mis-declared image. It is the same discipline `SIDECAR_DTYPE_NAMES`
#: applies to the dtype carrier: allow-list, never interpret. Add a syntax
#: only once a nested decode under it has been measured.
#:
#: The lossy syntaxes here are safe even though a lossy icon can decode to
#: a different colour space than it declares (RGB from `YBR_FULL_422` under
#: JPEG Baseline, from `YBR_ICT`/`YBR_RCT` under JPEG 2000):
#: `_decode_nested_pixels` takes the colour space from the decoder's meta
#: through the same `_decode_pixels` the top level uses, rewriting the
#: item's label to match. Admission only stops the gate refusing what a
#: decoder can read; it claims no decode -- a 12-bit SOF1 icon under
#: `.4.51` still fails to decode and keeps its loss row. `.4.81` and HTJ2K
#: decode through the imagecodecs fallback, under the labels
#: `_FALLBACK_PHOTOMETRICS` gives them.
#:
#: Written as UID strings rather than `pydicom.uid` names on purpose: the
#: names are not stable across pydicom versions.
_CARRIABLE_TRANSFER_SYNTAXES = frozenset({
    "1.2.840.10008.1.2",        # Implicit VR Little Endian (native)
    "1.2.840.10008.1.2.1",      # Explicit VR Little Endian (native)
    "1.2.840.10008.1.2.1.99",   # Deflated Explicit VR Little Endian
    "1.2.840.10008.1.2.2",      # Explicit VR Big Endian (native)
    "1.2.840.10008.1.2.5",      # RLE Lossless
    "1.2.840.10008.1.2.4.50",   # JPEG Baseline (Process 1), measured
    "1.2.840.10008.1.2.4.51",   # JPEG Extended (Process 2 & 4), measured
    "1.2.840.10008.1.2.4.57",   # JPEG Lossless, Non-Hierarchical
    "1.2.840.10008.1.2.4.70",   # JPEG Lossless, First-Order Prediction
    "1.2.840.10008.1.2.4.80",   # JPEG-LS Lossless
    "1.2.840.10008.1.2.4.81",   # JPEG-LS Near-Lossless, measured
    "1.2.840.10008.1.2.4.90",   # JPEG 2000 Image Compression (Lossless Only)
    "1.2.840.10008.1.2.4.91",   # JPEG 2000 Image Compression, measured
    "1.2.840.10008.1.2.4.201",  # HTJ2K Lossless, measured
    "1.2.840.10008.1.2.4.202",  # HTJ2K Lossless RPCL, measured
    "1.2.840.10008.1.2.4.203",  # HTJ2K, measured
})

#: The transfer syntaxes `_decode_pixels` decodes through `imagecodecs`
#: when pydicom cannot, so that `ingest()` accepts what
#: `Instance.get_pixel_data()` reads. **This is the one place to narrow
#: that.** pydicom's plugins with pydicom 3.0.2, Pillow 12.3.0 and
#: imagecodecs 2026.8.16 (`get_decoder(ts).available_plugins`):
#:
#: | Transfer syntax | pydicom plugins here | in this set |
#: | --- | --- | --- |
#: | .5 RLE Lossless | `pydicom` | no |
#: | .50 / .51 JPEG Baseline / Extended | `pillow`, 12-bit refused | yes, monochrome |
#: | .57 / .70 JPEG Lossless | none | yes |
#: | .80 / .81 JPEG-LS | none | yes |
#: | .90 / .91 JPEG 2000 | `pillow`, 16-bit multi-sample refused | yes |
#: | .201 / .202 / .203 HTJ2K | none | yes |
#:
#: HTJ2K: pydicom decodes it only with pylibjpeg-openjpeg, not a
#: dependency, and `jpeg2k_decode` reads it exactly, so it takes every
#: JPEG 2000 row below (`imagecodecs_handler.J2K_SYNTAXES` says why not
#: `htj2k_decode`).
#:
#: A JPEG Lossless or JPEG-LS file ingests when its decode matches its
#: header under a colour space `_FALLBACK_PHOTOMETRICS` labels for it. RLE
#: is out because pydicom's RLE decoder needs no dependency, and the
#: handler has no RLE arm: pydicom's is the one that decodes.
#:
#: **JPEG Baseline and Extended, monochrome only.** Pillow refuses 12-bit
#: JPEG Extended; `imagecodecs.jpeg_decode` returns pydicom's own
#: `JPEG-lossy.dcm` and `JPGExtended.dcm` value for value as DCMTK's
#: `dcmdjpeg` does, at imagecodecs 2024.6.1 and 2026.8.16. Colour stays
#: out (`_FALLBACK_JPEG`). UID strings, for the reason
#: `_CARRIABLE_TRANSFER_SYNTAXES` gives.
_IMAGECODECS_FALLBACK_SYNTAXES = frozenset({
    "1.2.840.10008.1.2.4.50",   # JPEG Baseline, monochrome
    "1.2.840.10008.1.2.4.51",   # JPEG Extended, monochrome
    "1.2.840.10008.1.2.4.57",   # JPEG Lossless, Non-Hierarchical
    "1.2.840.10008.1.2.4.70",   # JPEG Lossless, First-Order Prediction
    "1.2.840.10008.1.2.4.80",   # JPEG-LS Lossless
    "1.2.840.10008.1.2.4.81",   # JPEG-LS Near-Lossless
    "1.2.840.10008.1.2.4.90",   # JPEG 2000 (Lossless Only)
    "1.2.840.10008.1.2.4.91",   # JPEG 2000
    "1.2.840.10008.1.2.4.201",  # HTJ2K Lossless
    "1.2.840.10008.1.2.4.202",  # HTJ2K Lossless RPCL
    "1.2.840.10008.1.2.4.203",  # HTJ2K
})

#: The colour space the fallback stores for each declared one, per transfer
#: syntax: ``{syntax: {declared label: stored label}}``. pydicom's decoder
#: *states* what colour space it returned. `imagecodecs` does not,
#: and does not read PlanarConfiguration either, so the stored label is
#: what a decode under that syntax has been *measured* to return for that
#: declaration, and a declaration with no entry is refused. Keyed on
#: exactly `_IMAGECODECS_FALLBACK_SYNTAXES`; a syntax missing here labels
#: nothing.
#:
#: - **Monochrome and palette indices** come back as stored under every
#:   syntax here (measured: a PALETTE COLOR JPEG Lossless frame decodes to
#:   its index array, and pydicom's `as_array` applies no palette either).
#: - **RGB** maps to itself under all three families, where a colour
#:   decode is measured exact and interleaved, 8- and 16-bit. A
#:   planar/interleaved swap holds the same samples in the same shape, so
#:   no check after the decode would see one; only a measurement can.
#:   Under JPEG Lossless the RGB row is measured with
#:   `jpeg8_encode(lossless=True)`, whose 3-component streams decode
#:   exactly (predictors 1 and 5, every channel distinct so a plane swap
#:   would show); `ljpeg_encode` refuses three components, so measure with
#:   `jpeg8_encode` before concluding a colour row is unmeasured. YBR
#:   stays out under JPEG Lossless: no YBR stream was measured.
#: - `YBR_RCT` and `YBR_ICT` **map to RGB under JPEG 2000.**
#:   `jpeg2k_decode` undoes the codestream's colour transform and returns
#:   RGB, whatever the multiple-component-transform flag says (8- and
#:   16-bit), and pydicom's own plugins label that output RGB too.
#:   Repeating the declared label over RGB samples would mislabel them;
#:   refusing would turn away a file both doors can read.
#: - 8-bit `YBR_FULL` **maps to RGB under JPEG-LS.** A JPEG-LS stream has
#:   no colour transform, and `jpegls_decode` returns the YBR samples as
#:   stored, so the *handler* converts, with pydicom's
#:   `convert_color_space` -- the function pydicom's door applies, and
#:   what pydicom with pyjpegls stores for the same file. The conversion
#:   is `imagecodecs_handler.CONVERTS_TO`, so the read doors make it too.
#:   16-bit is refused here before the decode, by every door:
#:   `convert_color_space` refuses `uint16`. That is a documented limit.
#:
#: Which relabels the decoder has already done is data, not a branch on
#: syntax: `_FALLBACK_DECODER_CONVERTS`. A relabel under any other syntax
#: is a conversion the handler makes (`CONVERTS_TO`), 8-bit only.
_FALLBACK_GREY = {label: label for label in
                  ("MONOCHROME1", "MONOCHROME2", "PALETTE COLOR")}
_FALLBACK_J2K = {**_FALLBACK_GREY, "RGB": "RGB",
                 "YBR_RCT": "RGB", "YBR_ICT": "RGB"}
_FALLBACK_JPEGLS = {**_FALLBACK_GREY, "RGB": "RGB", "YBR_FULL": "RGB"}
_FALLBACK_LJPEG = {**_FALLBACK_GREY, "RGB": "RGB"}
#: JPEG Baseline and Extended: monochrome, and no palette, colour or YBR
#: row. `jpeg_decode` applies a colour transform to a 3-component stream
#: with no Adobe marker that pydicom and DCMTK do not (on
#: `SC_jpeg_no_color_transform.dcm`, 137 apart), so a colour label here
#: would be a guess; and 8-bit colour streams are ones Pillow decodes
#: before the fallback is asked.
_FALLBACK_JPEG = {label: label for label in ("MONOCHROME1", "MONOCHROME2")}
_FALLBACK_PHOTOMETRICS = {
    "1.2.840.10008.1.2.4.50": _FALLBACK_JPEG,
    "1.2.840.10008.1.2.4.51": _FALLBACK_JPEG,
    "1.2.840.10008.1.2.4.57": _FALLBACK_LJPEG,
    "1.2.840.10008.1.2.4.70": _FALLBACK_LJPEG,
    "1.2.840.10008.1.2.4.80": _FALLBACK_JPEGLS,
    "1.2.840.10008.1.2.4.81": _FALLBACK_JPEGLS,
    "1.2.840.10008.1.2.4.90": _FALLBACK_J2K,
    "1.2.840.10008.1.2.4.91": _FALLBACK_J2K,
    # HTJ2K: `jpeg2k_decode` undoes a reversible colour transform to the
    # exact RGB source, at 8 and 16 bits. An irreversible `YBR_ICT` stream
    # under .201 and .203 is stored as RGB within the lossy transform's
    # error, 1 at 8 bits and 2 at 16; the row is JPEG 2000's, whose
    # decoder it is.
    "1.2.840.10008.1.2.4.201": _FALLBACK_J2K,
    "1.2.840.10008.1.2.4.202": _FALLBACK_J2K,
    "1.2.840.10008.1.2.4.203": _FALLBACK_J2K,
}
#: The syntaxes whose decoder returns the stored label's colour space
#: itself, so a relabel there is a label change only (see above). Every
#: door reads this one table; do not give the handler a copy of its own.
_FALLBACK_DECODER_CONVERTS = frozenset({
    "1.2.840.10008.1.2.4.90",
    "1.2.840.10008.1.2.4.91",
    "1.2.840.10008.1.2.4.201",
    "1.2.840.10008.1.2.4.202",
    "1.2.840.10008.1.2.4.203",
})


#: The descriptors a nested payload is reshaped from, in a fixed order, with
#: the defaults `SidecarPixelLoader` applies. One tuple, read by one
#: function, so the provenance captured at ingest and the destination read
#: at export cannot be assembled differently.
_NESTED_GEOMETRY_TAGS = (
    ("0028,0010", 0),   # Rows
    ("0028,0011", 0),   # Columns
    ("0028,0002", 1),   # SamplesPerPixel
    ("0028,0008", 0),   # NumberOfFrames
    ("0028,0100", 8),   # BitsAllocated
    ("0028,0103", 0),   # PixelRepresentation
)


class _PhotometricRefusal(RuntimeError):
    """A multi-valued Photometric Interpretation on a file with pixel data.

    Raised by the export worker when the file it is about to write would
    carry more than one Photometric Interpretation and has a pixel
    element: from the pixel arms (`_write_pixel_geometry`), and for a
    pixel element built into `attributes` by hand
    (`_pixel_less_label_warning`). Judged on what the file would carry,
    not on the declaration. A `RuntimeError` subclass, handled exactly as
    `_J2kFrameRefusal` is: the instance is not written and counts as a
    failure. A distinct type so a caller can tell "this library will not
    write that label" apart from a failed write. A pixel-less file with
    several labels is written with a warning instead.
    """
    # The one refusal on this path. A format this library can read and
    # cannot write is otherwise warned about and written as the best
    # output; a multi-valued label has no best output (no single value can
    # be chosen without inventing one), and a file carrying two values of
    # a VM 1 attribute cannot be read back by this library: `ingest()`
    # hashes the label while decompressing, before anything examines it.
    # A pixel-less file has no decompression step and re-ingests cleanly,
    # which is why it is only warned about; `_readback_label_mismatch`
    # refuses it on arity under `verify_readback=True`. At one sample the
    # geometry resolver answers `MONOCHROME2`, so a multi-valued
    # *declaration* can still produce a single-valued, deliverable file --
    # which is why this is judged on `ds`, not on the declaration.


#: The Photometric Interpretations this library holds against the
#: transfer syntax a file is written under. Two callers,
#: two independent inputs: the export writer judges the label it just
#: put on `ds` against the syntax it is about to write, and
#: `_verify_readback` judges the label in the *delivered file* against
#: that file's own syntax -- so the verifier is a second wall rather
#: than the writer checking its own belief, and a hand-built file
#: reaches it.
#:
#: A **positive** rule, per PS3.3 C.7.6.3.1.2, and a label with no cell
#: here is judged inadmissible: a label a syntax does not define is
#: exactly what this is about.
#:
#: JPEG 2000 *Lossless* admits `YBR_RCT` and not `YBR_ICT`: its
#: codestream is reversible, and `YBR_ICT` names the irreversible
#: transform (PS3.5 8.2.4). Since #1080 this exporter writes every frame
#: it encodes with the transform as `YBR_RCT`, a `YBR_ICT` source
#: included (`_j2k_written_label`), so the strict row no longer refuses
#: its own output. Until then a `YBR_ICT` source kept its label over a
#: reversible codestream, and this row admitted it.
#:
#: `YBR_PARTIAL_422`/`YBR_PARTIAL_420` are not admitted under JPEG 2000:
#: the codestream holds full-sample components and PS3.5 A.4.4 gives no
#: subsampled label to a J2K codestream. Such a label is written as
#: declared with a WARNING, because `YBR_FULL` would misstate the value
#: range (PS3.3 C.7.6.3.1.2) and there is no bare `YBR_PARTIAL`.
#: `_compress_j2k` still encodes it `mct=False` (its case 3). One table
#: serves the writer and the readback so the two cannot disagree.
#:
#: Retired labels (`HSV`, `ARGB`, `CMYK`) are admitted everywhere. The
#: question here is what a *syntax* can carry, not whether a label is
#: current, and this exporter writes them as declared.
_PHOTOMETRIC_ANY_SYNTAX = frozenset({
    "MONOCHROME1", "MONOCHROME2", "PALETTE COLOR", "RGB",
    "YBR_FULL", "YBR_FULL_422", "HSV", "ARGB", "CMYK",
})
_ADMISSIBLE_PHOTOMETRICS = {
    # The three uncompressed syntaxes share a row. This exporter writes
    # only Explicit VR LE (`_create_ds`, #1107), but the readback reads a
    # file, and a hand-built one under Implicit VR LE or Explicit VR BE
    # must be judged by the same rule rather than falling through the
    # table.
    "1.2.840.10008.1.2": _PHOTOMETRIC_ANY_SYNTAX,
    "1.2.840.10008.1.2.1": _PHOTOMETRIC_ANY_SYNTAX,
    "1.2.840.10008.1.2.2": _PHOTOMETRIC_ANY_SYNTAX,
    "1.2.840.10008.1.2.4.90": _PHOTOMETRIC_ANY_SYNTAX | {"YBR_RCT"},
}

#: Why a label the written syntax does not admit is inadmissible, and
#: what the caller can do about it. Keyed on the label, because the
#: reason is a property of the label and not of the syntax: `YBR_ICT`
#: names a codestream transform wherever it appears, and
#: `YBR_PARTIAL_*` names a layout no syntax this exporter writes can
#: carry. The remedies differ for exactly that reason -- compressing
#: gets the transform labels a syntax that applies the transform they
#: name, and does nothing at all for the subsampled ones -- so a single
#: shared sentence would be false for two of the four.
_PHOTOMETRIC_INADMISSIBLE = {
    # Two entries since #1080, one clause: compressing applies the
    # reversible transform, which `YBR_RCT` names, so for `YBR_ICT` the
    # remedy says the file is then labelled `YBR_RCT`, and for `YBR_RCT`
    # it is true as it stood.
    "YBR_ICT": (
        "these two labels name the irreversible and reversible "
        "multiple-component transforms of a JPEG 2000 codestream, and "
        "uncompressed pixel data has no codestream to carry one.",
        "Export with use_compression=True, where the reversible transform "
        "is applied and the file is labelled YBR_RCT, or declare the label "
        "these bytes have with set_attr(\"0028,0004\", ...)."),
    "YBR_RCT": (
        "these two labels name the irreversible and reversible "
        "multiple-component transforms of a JPEG 2000 codestream, and "
        "uncompressed pixel data has no codestream to carry one.",
        "Export with use_compression=True, where the transform is applied "
        "and the label is true of the codestream, or declare the label "
        "these bytes have with set_attr(\"0028,0004\", ...)."),
    "YBR_PARTIAL_422": (
        "it names a subsampled layout that a full-sample (rows, cols, 3) "
        "array does not have, and no transfer syntax this exporter writes "
        "admits it.",
        "Declare the label these bytes have -- RGB or YBR_FULL -- with "
        "set_attr(\"0028,0004\", ...)."),
    None: (
        "no value of that name is defined for it.",
        "Declare one of the labels the syntax admits with "
        "set_attr(\"0028,0004\", ...)."),
}
_PHOTOMETRIC_INADMISSIBLE["YBR_PARTIAL_420"] = \
    _PHOTOMETRIC_INADMISSIBLE["YBR_PARTIAL_422"]


#: The labels pydicom converts to RGB on a default decode -- pydicom 3.0.2
#: `_process_color_space`'s own set -- which is the decode `ingest()`
#: makes and the readback's stored-sample decode does not. Its
#: conversion refuses any samples but unsigned 8-bit
#: (`convert_color_space`: `arr.dtype != np.dtype("u1")`), so a file
#: carrying one of these over 16-bit or int8 samples is conformant and
#: cannot be ingested.
_PYDICOM_CONVERTS = frozenset({"YBR_FULL", "YBR_FULL_422"})


def _pydicom_converts_samples_of(dtype) -> bool:
    """Whether pydicom's colour conversion takes samples of `dtype`.

    pydicom 3.0.2 `convert_color_space` refuses any array whose dtype is
    not `u1`. A `bool` mask is written at BitsAllocated 8 and reads back
    as `uint8`, so it counts as the samples it becomes.

    Args:
        dtype: A numpy dtype, or anything `np.dtype` accepts.

    Returns:
        bool: True for `uint8` and `bool`.
    """
    # One predicate for the readback's second decode and the export's
    # note, so the two cannot answer differently.
    dtype = np.dtype(dtype)
    return dtype == np.uint8 or dtype == np.bool_


#: The three elements a Photometric Interpretation can describe: the
#: integer one and the two float ones (PS3.3 C.7.6.24, C.7.6.25). Named
#: because the readback's reason has to say something different when the
#: file carries none of them -- the remedies in
#: `_PHOTOMETRIC_INADMISSIBLE` all talk about the pixels, and "export
#: with use_compression=True" is no help to an instance with nothing to
#: compress.
_PIXEL_ELEMENTS = ("PixelData", "FloatPixelData", "DoubleFloatPixelData")

#: The remedy for a label on an instance that has no pixel element at
#: all. Its own sentence rather than a fourth row in
#: `_PHOTOMETRIC_INADMISSIBLE`, because that table is keyed on the label
#: and this is a property of the file.
_PHOTOMETRIC_NO_PIXELS = (
    "This file carries no pixel element at all -- no (7fe0,0010), "
    "(7fe0,0008) or (7fe0,0009) -- so the label describes nothing and no "
    "remedy involving the pixels applies. An instance with no pixels "
    "should carry no (0028,0004); the value reaching the file is the one "
    "the graph declared.")

#: The remedy for an inadmissible label on an Icon Image Sequence item.
#: A property of the door, as `_PHOTOMETRIC_NO_PIXELS` is of the
#: file: the table's ICT/RCT remedy says "export with
#: use_compression=True", which is false for an icon, since
#: `_write_back_nested_pixels` writes every icon raw.
_PHOTOMETRIC_ICON = (
    "An icon is written uncompressed whatever transfer syntax the file "
    "carries (PS3.5 A.4 allows either, and this exporter never compresses "
    "one), so compressing the export does not change this. Declare the "
    "label these bytes have with set_attr(\"0028,0004\", ...) on that "
    "sequence item.")


def _written_photometric(value) -> Optional[str]:
    """One label, normalized for comparison against a syntax's row.

    Spelled as a Code String is (`_cs_spelling`), which is what a
    conformant reader takes from the file: `' rgb '` compares as `RGB`.
    The worker writes a declared label through the same helper, so the
    label judged is the label the file holds. A multi-valued value is not
    handled here; each caller checks for it at its own call site.

    Args:
        value: The Photometric Interpretation as held on `ds`, or None.

    Returns:
        Optional[str]: The normalized label, or None for an absent or
        empty value (there is no claim to judge). A value that is not
        text (`bytes`, a number) is read as the text of its `str`, as
        it was before #612: no row admits that, which is the answer. A
        `bytearray` or `memoryview` is read as the `bytes` it holds, and
        any other object as `a <its type's name>`, never its `str`,
        which can hold a memory address (#1079).
    """
    # Deliberately not `declared_int`'s rule, which reads `[1]` as "not
    # declared": that answers what the graph declared, this answers what
    # the file will carry. No one-element unwrap either: pydicom unwraps a
    # one-element value on assignment and returns a `str` for any
    # single-valued element it reads back, so no caller holds a
    # one-element list. A multi-valued one is refused by the writer
    # (`_PhotometricRefusal`) and fails the readback.
    if value is None:
        return None
    # #1079. The worker hands pydicom the `bytes` a `bytearray` or
    # `memoryview` holds, so the label judged is that label; `str()` of
    # either was `BYTEARRAY(B'YBR_...` or `<MEMORY AT 0X...`, a label no
    # file holds, and the second an address.
    value = _as_bytes(value)
    if not isinstance(value, (str, bytes, numbers.Number, list, tuple,
                              MultiValue)):
        return f"a {type(value).__name__}"
    return _cs_spelling(value if isinstance(value, str) else str(value)) \
        or None


#: The longest value a Code String may hold (PS3.5 6.2), and how much of a
#: declared label a correction note repeats. A label is a header value,
#: not patient-derived text, but a hand-built graph can hold any string
#: there, and a note must not become a vehicle for one.
_CS_MAX_CHARS = 16


def _cs_removed(text: str) -> Tuple[str, str]:
    """What `_cs_spelling` removes from the two ends of `text`.

    Args:
        text (str): A declared value, as text.

    Returns:
        Tuple[str, str]: The leading run and the trailing run removed.
    """
    # The spelling's own strip, Python's, so the note's clauses are about
    # what was removed and cannot name anything else. The end first: a
    # value that is nothing but whitespace has no start, and one that is
    # nothing but spaces is respelled silently as any trailing pad is.
    kept = text.rstrip()
    body = kept.lstrip()
    return kept[:len(kept) - len(body)], text[len(kept):]


def _cs_ends_named(removed) -> Optional[str]:
    """The whitespace that is not a space in `removed`, named by end and
    by code point: `its start (U+0009) and its end (U+000A)`. None when
    only spaces were removed, or nothing.

    Args:
        removed: `_cs_removed`'s answer for each value spoken for.
    """
    ends = []
    for name, runs in (("start", [lead for lead, _trail in removed]),
                       ("end", [trail for _lead, trail in removed])):
        others = set("".join(runs)) - {" "}
        if others:
            ends.append(f"its {name} ({_code_points(others)})")
    return " and ".join(ends) or None


def _code_points(chars) -> str:
    """`chars` named for a sentence: `U+0009, U+00A0`, sorted, each once."""
    return ", ".join(f"U+{ord(char):04X}" for char in sorted(set(chars)))


def _cs_quoted(value) -> str:
    """`value` quoted for a note or a row, at most a Code String's length
    of it, in ASCII: a character outside printable ASCII is written as
    its escape (``'RGB\\t'``, ``'RG\\xdf'``, ``'MONOCHROME2\\u0131'``), never
    raw."""
    # `ascii`, not `repr`: `repr` leaves a printable character outside
    # ASCII as it is, and a row is flattened on its way to the audit log,
    # so a no-break space quoted raw reads there as a space and the row
    # names a conformant spelling the file does not hold (#612).
    if isinstance(value, (str, bytes)) and len(value) > _CS_MAX_CHARS:
        return (f"{ascii(value[:_CS_MAX_CHARS])} "
                f"(cut at {_CS_MAX_CHARS} characters)")
    return ascii(value)


def _full_sample_label(label, samples):
    """`YBR_FULL` for `YBR_FULL_422` over three or more full samples.

    `YBR_FULL_422` names a subsampled layout that an interleaved array of
    full samples does not have; `YBR_FULL` names exactly those bytes and
    keeps the declared colour space. One rule for the top level
    (`_write_pixel_geometry`, #470) and an icon item
    (`_write_back_nested_pixels`, #646).

    Args:
        label: The label about to be written, or None.
        samples (int): Samples per pixel of the element just written.

    Returns:
        `"YBR_FULL"` when `label` spells `YBR_FULL_422` and `samples` is
        three or more; otherwise `label` itself.
    """
    # Spelled by `_written_photometric`, as the judgement that follows it
    # spells the label, so the two cannot disagree about which label this
    # is. Below three samples it is not this rule's: at one the top
    # level's resolver has already answered, and two is a shape no
    # interpretation names.
    if samples >= 3 and _written_photometric(label) == "YBR_FULL_422":
        return "YBR_FULL"
    return label


def _holds_bytes(value) -> bool:
    """Whether a graph value is `bytes`, or a list, tuple or `MultiValue`
    directly holding one.

    A `bytes` label is written as held (#612, owner ruling of 2026-10-11).
    The question is put to the graph, never to the pydicom dataset:
    pydicom hands a `bytes` Code String back as text, and a one-value
    list of them as that one text value, so on the dataset the two cannot
    be told from a label held as text.

    A `bytearray` or `memoryview` is the `bytes` it holds (#1079): the
    worker writes it as those bytes (`_label_as_written`), so it is asked
    the same question.
    """
    if isinstance(value, _BYTES_LIKE):
        return True
    return isinstance(value, (list, tuple, MultiValue)) and any(
        isinstance(one, _BYTES_LIKE) for one in value)


#: The values `_holds_bytes` reads as `bytes`, and `_label_as_written`
#: and `_written_photometric` turn into the `bytes` they hold (#1079).
_BYTES_LIKE = (bytes, bytearray, memoryview)


def _as_bytes(value):
    """A `bytearray` or `memoryview` as the `bytes` it holds, alone or as
    a member of a list or tuple (a new list or tuple); anything else as
    it is, the same object."""
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (list, tuple)) and any(
            isinstance(one, (bytearray, memoryview)) for one in value):
        return type(value)(bytes(one) if isinstance(
            one, (bytearray, memoryview)) else one for one in value)
    return value


def _cs_falls_back(text: str) -> str:
    """The characters that make `_cs_spelling` fall back for `text`: those
    of its `a`-`z` spelling a file cannot hold. Empty when it does not."""
    return _cs_unencodable(text.strip().translate(_CS_UPPER))


def _label_values(attributes) -> list:
    """The declared values of (0028,0004), as a list, when the element
    holds text or a list of values."""
    # Not a lone `bytes`: it is not respelled at all.
    value = attributes.get("0028,0004")
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, MultiValue)):
        return list(value)
    return []


def _label_as_written(attributes) -> Tuple[Mapping, Optional[str]]:
    """The attributes the worker writes from, with (0028,0004) spelled as a
    CS value is defined, and the correction note when that changed what a
    reader sees.

    PS3.5 6.2 defines a Code String as upper case with insignificant
    leading and trailing spaces, so a declared `' rgb '` is written as
    `RGB`: the same label, spelled as defined, with the samples untouched.
    The spelling is `_cs_spelling`'s: whitespace is removed from the ends
    and only `a`-`z` are upper-cased, so a label holding a letter outside
    ASCII keeps it (`'rgß'` is written `RGß`). Whitespace other than the
    space that was removed (``'RGB\\t'`` is written `RGB`) is named in the
    note by code point. A label the file could not hold so spelled is
    written by `_cs_spelling`'s fallback, and `_label_fallback_warning`
    speaks for it, not this note. A multi-valued declaration has each
    text value respelled; anything that is not text (`bytes`, a number)
    is left as it is. Only `0028,0004` is respelled; other Code String
    elements are written as held.

    Args:
        attributes (Mapping): An instance's or sequence item's attributes.
            Never modified.

    Returns:
        Tuple[Mapping, Optional[str]]: The mapping to write from -- a
        shallow copy holding the respelled value (or the `bytes` a
        `bytearray` or `memoryview` label holds, #1079), or `attributes`
        itself when there is nothing to change -- and a one-sentence INFO note
        when the respelling changes what a reader sees, else None. A
        trailing pad alone (`'RGB '`) is respelled silently, because the
        file pads anyway.
    """
    # Unrespelled, `' rgb '` reaches the file as `' rgb'` (a CS is
    # right-stripped on read, never left-stripped or case-folded), and
    # pydicom and `ingest()` refuse that file.
    #
    # A copy, never the graph: the worker runs in the caller's process
    # under threads, so writing the spelling back onto `inst.attributes`
    # would edit the live graph from an export.
    #
    # Both readers of the declaration must take the copy: `_merge`,
    # because pydicom emits `UserWarning: Invalid value for VR CS` when
    # the raw value is assigned, and `_write_pixel_geometry`, because it
    # falls back to the declared value when the resolver answers None and
    # would write the raw spelling back over the corrected one. Nothing
    # else reads `0028,0004` from the worker's attributes.
    # `DicomExporter._merge_sequences` respells each item's `0028,0004`
    # through this before its `_merge` for the same two reasons one depth
    # down (an icon labelled `' rgb'` is also dropped by this library's
    # own re-ingest); its note names the item.
    value = attributes.get("0028,0004")
    # #1079. A `bytearray` or `memoryview` label, alone or in a list, is
    # the `bytes` it holds, and is written as a `bytes` label is. Handed
    # to pydicom as it was, a bare `bytearray` was read as 12 values (one
    # per byte) and refused, a listed one was judged by its `str()`
    # (`BYTEARRAY(B'YBR_`) under a WARNING about a label the file did not
    # hold, and a `memoryview` was quoted by its address. `_merge` and
    # both `_write_pixel_geometry` writes read this copy, so this is the
    # one place the label is converted.
    as_bytes = _as_bytes(value)
    if as_bytes is not value:
        attributes = dict(attributes)
        attributes["0028,0004"] = value = as_bytes
    # Text only. A `bytes` label is written as held (owner ruling,
    # 2026-10-11): a file that states a binary VR for (0028,0004) brings
    # one in, and a source's own label exports as it did before #612.
    if isinstance(value, str):
        declared = [value]
        written_value = _cs_spelling(value)
        if written_value == value:
            return attributes, None
    elif isinstance(value, (list, tuple, MultiValue)) and any(
            isinstance(v, str) for v in value):
        declared = list(value)
        written_value = [_cs_spelling(v) for v in value]
        if written_value == declared:
            return attributes, None
    else:
        return attributes, None
    copy = dict(attributes)
    copy["0028,0004"] = written_value
    written = [written_value] if isinstance(written_value, str) \
        else written_value
    # Each declared value as the text it was read as; a value that is not
    # text was not respelled and has nothing to say here, and neither has
    # one written by the fallback, which is not "the same label" and has
    # its own WARNING. The clauses are read off the spelling's own
    # operations -- `a`-`z`, and what `_cs_removed` says was taken from
    # each end -- so each is said only where that operation changed
    # something. With Python's own predicates a tab read as "its leading
    # spaces removed" and `ß` as "its letters upper-cased" (#612).
    fell_back = [isinstance(d, str) and bool(_cs_falls_back(d))
                 for d in declared]
    texts = [d for d, fallen in zip(declared, fell_back)
             if isinstance(d, str) and not fallen]
    removed = [_cs_removed(text) for text in texts]
    changes = []
    if any(text.translate(_CS_UPPER) != text for text in texts):
        changes.append("its letters upper-cased")
    if any(" " in lead for lead, _trail in removed):
        changes.append("its leading spaces removed")
    # Whitespace that is not a space, at either end: removed as it was
    # before #612, and said, which it was not (a trailing tab went with
    # no note at all). Named by code point and by end, never written raw
    # into a note.
    ends = _cs_ends_named(removed)
    if ends:
        changes.append(
            f"the whitespace that is not a space removed from {ends}")
    # Nothing to say: trailing spaces alone were removed, and the file
    # pads with them anyway.
    if not changes:
        return copy, None
    # Neither list quotes a value the fallback wrote: this sentence says
    # "the same label", and that value is another one.
    spelled = ", ".join(
        _cs_quoted(d) for d, fallen in zip(declared, fell_back)
        if not fallen)
    as_written = ", ".join(
        _cs_quoted(w) for w, fallen in zip(written, fell_back)
        if not fallen)
    return copy, (
        f"PhotometricInterpretation {spelled} is not a defined Code String "
        f"spelling; written as {as_written}, the same label with "
        f"{' and '.join(changes)} "
        f"(PS3.5 6.2: a CS value is upper case, and its leading and "
        f"trailing spaces are not significant). The samples are unchanged.")


def _label_fallback_warning(attributes, in_file=None) -> Optional[str]:
    """The WARNING for a declared (0028,0004) the file cannot hold as
    `a`-`z` spells it, or None.

    A character above U+00FF cannot be written in a Code String, so such
    a label is written by `_cs_spelling`'s fallback, Python's own
    upper-casing, which is what releases before #612 wrote for it
    (`'monochrome2ı'` as `MONOCHROME2I`). That is another value, not a
    spelling of the declared one, so it is a WARNING and not the INFO
    note; every later sentence about the label quotes it as written.

    Args:
        attributes (Mapping): An instance's or sequence item's attributes.
        in_file (Optional[list]): The values of (0028,0004) the dataset
            about to be written holds, when the caller can say. A value
            whose fallback spelling is not among them is not spoken for:
            something else was written. None for a caller that writes
            the label as respelled and nothing after (a sequence item).

    Returns:
        Optional[str]: One sentence per such value, naming the characters
        by code point and the label written, and any whitespace other
        than the space that went from its ends (the INFO note, which
        names that for every other label, is not written for this one);
        None when there is none, or when the fallback cannot be encoded
        either (the file fails, with its own row, as it did
        before #612).
    """
    said = []
    for text in _label_values(attributes):
        if not isinstance(text, str):
            continue
        held = _cs_falls_back(text)
        written = _cs_spelling(text)
        if not held or _cs_unencodable(written):
            continue
        if in_file is not None and written not in map(
                _written_photometric, in_file):
            continue
        ends = _cs_ends_named([_cs_removed(text)])
        stripped = (f", with the whitespace that is not a space removed "
                    f"from {ends}") if ends else ""
        said.append(
            f"PhotometricInterpretation {_cs_quoted(text)} holds a "
            f"character the file cannot hold ({_code_points(held)}); it "
            f"was written as {_cs_quoted(written)}, its upper case by "
            f"Unicode's rules{stripped}, and that is the label any other "
            f"row about this file quotes.")
    return " ".join(said) or None


def _label_inadmissibility(label, syntax_uid) -> Optional[Tuple[str, str]]:
    """The table's `(clause, remedy)` for a label `syntax_uid` does not admit.

    Args:
        label (Optional[str]): The label, already normalized by
            `_written_photometric`.
        syntax_uid: The transfer syntax UID the file is written under.

    Returns:
        Optional[Tuple[str, str]]: The clause and remedy from
        `_PHOTOMETRIC_INADMISSIBLE`; None when the syntax has no row in
        `_ADMISSIBLE_PHOTOMETRICS`, when there is no label, or when the
        label is admitted.
    """
    # The one judgement: the writer's sentence (`_photometric_warning`),
    # the readback's (`_readback_label_mismatch`) and the icon's
    # (`_icon_label_warning`) each call this and keep only their own
    # sentence and remedy override, so an icon is judged by the top
    # level's rule and not by a copy of it. A syntax with no row is not
    # judged: the table holds measured rows only, as
    # `_FALLBACK_PHOTOMETRICS` does.
    admitted = _ADMISSIBLE_PHOTOMETRICS.get(str(syntax_uid))
    if admitted is None or label is None or label in admitted:
        return None
    return _PHOTOMETRIC_INADMISSIBLE.get(label,
                                         _PHOTOMETRIC_INADMISSIBLE[None])


def _photometric_warning(label, syntax_uid, *,
                         has_pixels: bool,
                         remedy: Optional[str] = None) -> Optional[str]:
    """One sentence for a label the written syntax does not admit.

    Args:
        label (Optional[str]): The normalized label (`_written_photometric`).
        syntax_uid: The transfer syntax UID the file is written under.
        has_pixels (bool): Whether the file carries a pixel element.
            Keyword-only, no default. A pixel-less file gets the
            `_PHOTOMETRIC_NO_PIXELS` remedy instead of the table's.
        remedy (Optional[str]): Replaces the table's remedy for a file
            with pixels, where the door makes the table's false (the #771
            fallback). None keeps the table's.

    Returns:
        Optional[str]: A sentence naming what was declared, what the file
        was written under, and which one the code used -- everything the
        compliance report row has to carry. None when the syntax has no
        row, when there is no label, or when the label is admitted.
    """
    # `has_pixels` has no default so a caller has to say which kind of
    # file it is judging: every remedy in `_PHOTOMETRIC_INADMISSIBLE`
    # talks about the pixels, and "export with use_compression=True"
    # cannot help an instance with nothing to compress.
    found = _label_inadmissibility(label, syntax_uid)
    if found is None:
        return None
    clause, table_remedy = found
    remedy = table_remedy if remedy is None else remedy
    if has_pixels:
        kept = ("The label was written as declared, over the samples the "
                "instance held, and neither was changed.")
    else:
        kept = "The label was written as declared."
        remedy = _PHOTOMETRIC_NO_PIXELS
    return (f"PhotometricInterpretation {_cs_quoted(label)} is not a label "
            f"the transfer syntax this file was written under admits "
            f"({syntax_uid}): {clause} {kept} {remedy}")


def _pixel_less_label_warning(ds) -> Optional[str]:
    """The label judgement for the arm that writes no pixel element.

    For an instance with none -- an SR, or a waveform-only file carrying a
    pixel descriptor it has no use for -- whose declared `0028,0004`
    `_merge` has already put on `ds`. Call it on `ds` after
    `_finalize_dataset`, so the syntax judged is the one the file will
    carry. A multi-valued label is warned about and written as declared;
    `verify_readback=True` still fails it on the arity
    (`_readback_label_mismatch`).

    Args:
        ds (pydicom.Dataset): The finalized dataset about to be written.

    Returns:
        Optional[str]: The WARNING sentence, or None when there is no
        label, the syntax has no row in `_ADMISSIBLE_PHOTOMETRICS`, or the
        label is admitted.

    Raises:
        _PhotometricRefusal: When a pixel element built into `attributes`
            by hand reached this arm and the label is multi-valued.
    """
    # `_write_pixel_geometry` judges the label on the two arms that write
    # a pixel element; this arm never calls it, so without this the label
    # would reach the file unexamined.
    #
    # Read off `ds`, never off the worker's `written_syntax`: a file with
    # no pixel data is written natively even under `compression="j2k"`
    # (`_compress_j2k` has nothing to encode and leaves `file_meta`
    # alone) while `written_syntax` says JPEG 2000, and the J2K row
    # admits `YBR_RCT`.
    #
    # A multi-valued label is only warned about here because a pixel-less
    # file re-ingests carrying both values; the pixel arms refuse it
    # because such a file cannot be read back.
    label = ds.get("PhotometricInterpretation")
    if label is None:
        return None
    # A pixel element can still reach this arm: `set_attr("7fe0,0010",
    # ...)` on an instance with no pixel array is written by `_merge`,
    # and no pixel arm runs. Such a file is judged here -- nothing else
    # judges it -- but with the sentences true of a file that has pixels,
    # and a multi-valued label on it gets the pixel arms' refusal, whose
    # reason holds for it. Do not assume "no pixel element" on this arm.
    has_pixels = any(kw in ds for kw in _PIXEL_ELEMENTS)
    if isinstance(label, (list, tuple, MultiValue)) and len(label) > 1:
        if has_pixels:
            raise _multi_valued_refusal(label)
        return (f"PhotometricInterpretation (0028,0004) is VM 1; this "
                f"instance, which has no pixel element, declares "
                f"{len(label)} values "
                f"({', '.join(_cs_quoted(str(v)) for v in label)}). "
                f"Written as declared: a file with no pixels re-ingests "
                f"carrying all of them. {_PHOTOMETRIC_NO_PIXELS}")
    return _photometric_warning(
        _written_photometric(label),
        str(getattr(ds.file_meta, "TransferSyntaxUID", "") or ""),
        has_pixels=has_pixels)


def _multi_valued_refusal(written) -> "_PhotometricRefusal":
    """The refusal for a file with pixels declaring several labels.

    One sentence for both places that raise it: the pixel arms
    (`_write_pixel_geometry`) and a pixel element built into `attributes`
    by hand, which reaches the third arm.

    Args:
        written: The multi-valued label as the file would carry it.

    Returns:
        _PhotometricRefusal: The exception, for the caller to raise.
    """
    return _PhotometricRefusal(
        f"PhotometricInterpretation (0028,0004) is a single value; "
        f"this instance declares {len(written)} "
        f"({', '.join(_cs_quoted(str(v)) for v in written)}). A file "
        f"carrying more than one cannot be read back by this library "
        f"at all -- ingest refuses it before any label is examined -- "
        f"so no output here would be honest, which is why this one "
        f"case is refused where an inadmissible label is written with "
        f"a warning. Declare one label with "
        f"set_attr(\"0028,0004\", ...).")


#: The uncompressed syntax an icon's label is judged against. Any
#: of the three native rows would do -- they are one set -- and this is the
#: one `_create_ds` writes (Explicit VR Little Endian since #1107). A key
#: into `_ADMISSIBLE_PHOTOMETRICS`, never a write: no output follows it.
_ICON_WRITTEN_SYNTAX = "1.2.840.10008.1.2.1"


def _icon_label_warning(label, at) -> Optional[str]:
    """The WARNING for an icon label uncompressed pixel data does not admit.

    Judged against the **uncompressed** row whatever syntax the file
    carries, because an icon is always written raw
    (`_write_back_nested_pixels`). The table's clause is kept and its
    remedy replaced by `_PHOTOMETRIC_ICON`.

    Args:
        label (Optional[str]): The normalized label
            (`_written_photometric`).
        at (str): The item's path in `_item_path_words`' spelling.

    Returns:
        Optional[str]: The WARNING sentence, or None when the label is
        admitted or absent.
    """
    # Not the file's row: the J2K row admits `YBR_RCT`, and a `YBR_RCT`
    # icon inside a `.90` file holds no codestream for the label to be
    # true of.
    found = _label_inadmissibility(label, _ICON_WRITTEN_SYNTAX)
    if found is None:
        return None
    clause, _remedy = found
    return (f"PhotometricInterpretation {_cs_quoted(label)} on the icon at "
            f"{at} is not a label uncompressed pixel data admits: {clause} "
            f"The label was written as declared, over the samples the item "
            f"held, and neither was changed. {_PHOTOMETRIC_ICON}")


def _icon_label_samples_warning(label, samples, at) -> Optional[str]:
    """The WARNING for an icon label its own sample count contradicts (#1081).

    `RGB` over one sample per pixel, or `MONOCHROME2` over three: the
    contradiction the top level corrects
    (`pixel_geometry.resolve_photometric_interpretation`, the same
    predicate, asked of the label alone). An icon is not corrected: by
    the warn-and-write rule its label is written as declared, over the
    samples it held, with this row.

    Args:
        label: The label the item holds, as written (after
            `_full_sample_label`).
        samples (int): The item's own SamplesPerPixel.
        at (str): The item's path in `_item_path_words`' spelling.

    Returns:
        Optional[str]: The WARNING sentence, or None: no label at all
        (the predicate's default for an absent label is no
        contradiction), a label that is not one text value, or a label
        that agrees with the sample count.
    """
    if not isinstance(label, str) or not label.strip():
        return None
    if resolve_photometric_interpretation(
            {"0028,0004": label}, samples) is None:
        return None
    names = ("a one-sample image" if samples >= 3 else "a colour image")
    return (f"PhotometricInterpretation {_cs_quoted(label)} on the icon at "
            f"{at} names {names}, and the item declares {samples} "
            f"{'sample' if samples == 1 else 'samples'} per pixel. The "
            f"label was written as declared, over the samples the item "
            f"held, and neither was changed. {_PHOTOMETRIC_ICON}")


def _icon_label_arity_warning(label, at) -> str:
    """The WARNING for an icon declaring several labels.

    The icon is written as declared, not refused. This library's own
    ingest drops such an icon with the unrouted `DATA_LOSS` row, which the
    sentence says.

    Args:
        label: The multi-valued label.
        at (str): The item's path in `_item_path_words`' spelling.

    Returns:
        str: The WARNING sentence.
    """
    # Not refused, unlike a multi-valued top-level label: an icon is not a
    # reason to lose the instance, and the user can fix it with one
    # `set_attr`.
    quoted = ", ".join(_cs_quoted(str(v)) for v in label)
    return (f"PhotometricInterpretation (0028,0004) is VM 1; the icon at "
            f"{at} declares {len(label)} values ({quoted}). Written as "
            f"declared, over the samples the item held; this library's own "
            f"ingest drops an icon so labelled, with a DATA_LOSS row. "
            f"Declare one label with set_attr(\"0028,0004\", ...) on that "
            f"sequence item.")


#: PixelRepresentation (0028,0103) in the words PS3.5 6.2 uses, for the
#: one place that has to name a declared value in prose. A value
#: outside the two the standard defines is named as such rather than
#: guessed at: `declared_int` will have read it as an integer, and a
#: correction note saying "PixelRepresentation 2 (unsigned)" would be a
#: second wrong claim about the same element.
_SIGNEDNESS = {0: "unsigned", 1: "signed"}
_UNDEFINED_SIGNEDNESS = "neither 0 nor 1, the only values defined"


#: The numpy dtype an integer frame decodes to, keyed on BitsAllocated
#: and indexed by PixelRepresentation: `(unsigned, signed)`. A bare
#: `uint16 if bits > 8 else uint8` decodes a 32-bit frame two times too
#: wide and a 64-bit one four times too wide.
#:
#: **Callers must keep the** `bits > 8` **rule as a fallback rather than
#: subscripting this table directly** (`_integer_dtype` does). The keys
#: are the four widths a numpy integer array can actually have, and DICOM
#: declares widths that are not among them: `BitsAllocated 1` is a real
#: ingested population -- a binary Segmentation, whose packed bits
#: pydicom unpacks to one uint8 per pixel -- and `BitsAllocated 12`
#: arrives as uint16. A dict-only lookup turns both into a `KeyError` on
#: the load path.
_INTEGER_DTYPE_BY_BITS = {
    8:  (np.uint8,  np.int8),
    16: (np.uint16, np.int16),
    32: (np.uint32, np.int32),
    64: (np.uint64, np.int64),
}


def _integer_dtype(bits: int, pixel_representation: int):
    """The dtype for a declared width and signedness, table then fallback.

    Args:
        bits (int): BitsAllocated. A width not in `_INTEGER_DTYPE_BY_BITS`
            (1, 12, ...) falls back to 16 bits above 8, else 8 bits.
        pixel_representation (int): 1 for signed; anything else unsigned.

    Returns:
        type: The numpy integer dtype.
    """
    # The one place this mapping is spelled; do not reintroduce an inline
    # `uint16 if bits > 8 else uint8`, which returns an unsigned dtype for
    # a signed frame.
    unsigned, signed = _INTEGER_DTYPE_BY_BITS.get(
        bits, (np.uint16, np.int16) if bits > 8 else (np.uint8, np.int8))
    return signed if pixel_representation == 1 else unsigned


def nested_item_geometry(attributes) -> tuple:
    """The reshape descriptors of one sequence item, from its attributes.

    Args:
        attributes (Mapping): A `DicomItem.attributes`-shaped mapping.
            An absent or empty descriptor takes the default
            `SidecarPixelLoader` applies (1 sample, 8 bits, 0 otherwise).

    Returns:
        tuple: `(rows, cols, samples, frames, bits, pixel_representation)`.
    """
    return tuple(int(attributes.get(tag, default) or default)
                 for tag, default in _NESTED_GEOMETRY_TAGS)


@dataclass
class NestedPixelRef:
    """Where one nested payload's bytes live in the sidecar.

    A reference, not a loader: the export builds a `SidecarPixelLoader`
    from it at the point of use, from the item the path resolves to then
    (see `_write_back_nested_pixels`). Mutable because
    `_rewire_sidecar_loaders` repoints `offset`/`length` after a
    compaction, as it does for the top-level loader.

    Attributes:
        sidecar_path: The sidecar file holding the bytes.
        offset: Byte offset of the payload in the sidecar.
        length: Byte length of the payload.
        alg: The compression the frame was stored with (`'zlib'`).
        blob_hash: The payload's sha256, or None.
        geometry: The descriptors the enclosing item declared when these
            bytes were wired to it (`nested_item_geometry`) -- provenance,
            not a reshape target. The export compares it with the item the
            path resolves to, and a mismatch means an index shifted.
    """
    # Not a `SidecarPixelLoader`: a loader carries the geometry it will
    # reshape against, and the path is recorded at ingest and resolved at
    # export, while hydration, audit, remediation and redaction can change
    # the sequence's contents in between. A loader built at ingest would
    # reshape a shifted icon against its old numbers and succeed, writing
    # the wrong bytes into the wrong item, silently. So the loader is
    # built at the point of use, and there is one construction site and
    # no stored geometry to disagree with the graph.
    #
    # The `geometry` comparison is the shift guard, not belt-and-braces:
    # the loader does not raise on a mismatch. Given more elements than
    # the target shape needs, `SidecarPixelLoader.__call__` takes its
    # padding fallback (`if arr.size >= target_size: arr =
    # arr[:target_size]`) and silently truncates; given fewer, it returns
    # a 1-D array. That fallback exists for the one-byte DICOM pad on an
    # odd-length frame and must not be tightened, because the top-level
    # path depends on it. The guard compares descriptors, not byte counts:
    # `BitsAllocated // 8` is 0 for a 1-bit icon and would refuse every
    # one as a shift.
    sidecar_path: str
    offset: int
    length: int
    alg: str
    blob_hash: Optional[str] = None
    geometry: Optional[tuple] = None

#: Indices into the encapsulated Pixel Data fragment stream. Not data,
#: and so not a loss -- a different question from `_is_routed`'s, which
#: is why it is a different name rather than another member of it.
#:
#: The Extended Offset Table is byte offsets and lengths relative to the
#: first fragment item tag, and (7fe0,0003) is that stream's total
#: length. Ingest decodes the pixel data and the export re-writes it
#: uncompressed, so the fragment layout these describe does not exist in
#: the exported file: they cannot be carried, and their absence loses
#: nothing recoverable. The pixels themselves round-trip exactly.
#: Reporting them would put two `DATA_LOSS` rows on every encapsulated
#: instance carrying an Extended Offset Table.
#:
#: These three (`OV`, `OV`, `UV`) are not the group's bulk bytes, and
#: `import_files`' reason clause says "binary-VR elements are not held in
#: the object graph", which exempting them keeps true. The group is skipped
#: before `populate_attrs` weighs any VR, so `OV`'s membership of
#: `BINARY_VRS` there (#735) does not reach them. A future member of this
#: group has to be added here *or* given a reason clause of its own -- do
#: not let it inherit this one.
_DERIVED_PIXEL_INDEX_TAGS = frozenset({
    Tag(0x7fe0, 0x0001),   # Extended Offset Table
    Tag(0x7fe0, 0x0002),   # Extended Offset Table Lengths
    Tag(0x7fe0, 0x0003),   # Encapsulated Pixel Data Value Total Length
})

#: The retention boundary for unrouted binary values, in bytes: a value
#: at or below it is held in the object graph whatever its wire VR
#: (`OB`/`OW`/`OF`/`OD`/`OL` and `UN` alike); a value above it is
#: dropped with a `DATA_LOSS` row, whatever its wire VR.
#:
#: One rule for both populations, because VR is not the property that
#: matters: under Implicit VR every private element *is* `UN`, so a
#: VR-keyed gate would treat the identical bytes differently by transfer
#: syntax, and de-identification outcome and memory footprint would track
#: the wire format rather than the data.
#:
#: 65534 is not a round number pulled from the air; it is PS3.5's own
#: boundary. It is the largest value length a 16-bit explicit-VR length
#: field can carry (§7.1.2), and §6.2.2 Note 4 obliges every conformant
#: explicit-VR encoder to relabel anything longer as `UN` -- so at and
#: below this size the wire itself can still say what an element is in
#: either syntax, and a retention rule keyed here cannot be told two
#: stories about one value. (A leaf value's raw length is
#: syntax-independent; sequence lengths are not, which is one reason
#: recovered sequences are exempt from this rule -- see the `UN`
#: handling in `populate_attrs`.) It also bounds what retention can
#: cost: at most 64 KiB per element resident (about 87 KiB as base64 in
#: `attributes_json`, where `_split_core_and_private` keeps every
#: `bytes` value), which keeps "usually small" true by construction
#: while the megabyte vendor blobs -- the population the memory
#: guarantee on 100GB+ datasets is about -- stay out of the graph and
#: in the loss report. Pixel and waveform bytes are unaffected either
#: way: they are routed to the sidecar before this rule is consulted.
BINARY_RETENTION_MAX_BYTES = 65534

#: The SOP Classes of the Encapsulated Document IODs, whose module makes
#: Encapsulated Document (0042,0011) Type 1 (PS3.3 C.24.2): PDF, CDA, STL,
#: OBJ and MTL. A document over `BINARY_RETENTION_MAX_BYTES` is not held by
#: ingest, so such an instance is written without it;
#: `Session._report_documents_not_written` says so with one `WARNING` row
#: per written instance (#946). Keeping the document is #1252.
ENCAPSULATED_DOCUMENT_CLASSES = frozenset({
    "1.2.840.10008.5.1.4.1.1.104.1",
    "1.2.840.10008.5.1.4.1.1.104.2",
    "1.2.840.10008.5.1.4.1.1.104.3",
    "1.2.840.10008.5.1.4.1.1.104.4",
    "1.2.840.10008.5.1.4.1.1.104.5",
})


#: The pixel-interpretation lookup tables, which `_retention_limit_for`
#: keeps up to `LUT_RETENTION_MAX_BYTES` rather than
#: `BINARY_RETENTION_MAX_BYTES` (#902): LUT Data (Modality and VOI LUT
#: sequences, at any nesting), the retired Gray LUT Data, the Red, Green and
#: Blue Palette Color LUT Data, and their Segmented twins. All even group,
#: so never private.
LUT_DATA_TAGS = frozenset({
    "0028,3006", "0028,1200",
    "0028,1201", "0028,1202", "0028,1203",
    "0028,1221", "0028,1222", "0028,1223",
})

#: 65536 entries x 3 words x 2 bytes, one ceiling for all eight tags (owner
#: ruling on #902, Q4 A, reconfirmed after review). A LUT Descriptor
#: declares at most 65536 entries, so a conformant non-segmented table is
#: at most 131072 bytes and never reaches this. For the segmented tags the
#: figure assumes each segment covers at least one entry for at most three
#: words; PS3.3 C.7.9.2 fixes the expanded table's entry count and does not
#: itself bound the segments, so this is a ruled cap, not the standard's
#: number. Do not "tighten" it to 131072: that was tried and overruled.
#: The cost is bounded: three tables at the cap are 1.125 MiB raw per
#: instance, about 1.5 MiB as base64 in `attributes_json`; three full
#: non-segmented palettes are 384 KiB, about 512 KiB. These are what decide
#: how an image's pixels display; dropping one left a colour image with one
#: palette of three, or a VOI LUT item with a descriptor and no data, both
#: under PASS (a STANDARD loss does not grade).
LUT_RETENTION_MAX_BYTES = 393216


def _retention_limit_for(tag: str) -> int:
    """The most bytes an unrouted binary value of `tag` is retained at (#902).

    `LUT_RETENTION_MAX_BYTES` for the pixel-interpretation LUTs
    (`LUT_DATA_TAGS`), `BINARY_RETENTION_MAX_BYTES` for everything else.
    Read at both gates in `populate_attrs` -- the binary-VR arm and the
    `UN` arm, so a `UN` LUT Data is still gated as its `OW` twin (review
    of #900, F6) -- and by the drop row, so the row names the limit that
    applied.

    Args:
        tag (str): The element's `gggg,eeee` tag, lowercase.
    """
    if tag in LUT_DATA_TAGS:
        return LUT_RETENTION_MAX_BYTES
    return BINARY_RETENTION_MAX_BYTES


#: Private VRs whose Python value must be an integer, mapped to the
#: inclusive range each can actually encode (PS3.5 Table 6.2-1; `AT` is
#: a four-byte tag, so it takes `UL`'s range).
#:
#: They are here for two reasons and the second is not the first over
#: again. pydicom accepts a `str` at `add_new` for these -- with a
#: `UserWarning` -- and then raises `struct.error: required argument is
#: not an integer` from `filewriter.write_numbers` when the dataset is
#: written, which fails the whole export rather than the offending
#: element (pydicom 3.0.2, for `US`, `UL` and `FL`; the siblings by the
#: same encoding rule). And being an `int` is not enough either:
#: `add_new` accepts any Python integer without complaint, so a private
#: `US` holding `70000` writes an element `_merge` reports no loss for
#: and then raises `OSError: 'H' format requires 0 <= number <= 65535`
#: out of the export -- past `_merge`'s `try`, so again the file rather
#: than the element. A source element is always in range; this is the
#: value a later `set_attr` or a remediation rule put there, and such a
#: value must take the fallback.
_INTEGER_VR_RANGE = {
    'US': (0, 0xFFFF),
    'SS': (-0x8000, 0x7FFF),
    'UL': (0, 0xFFFFFFFF),
    'SL': (-0x80000000, 0x7FFFFFFF),
    'UV': (0, 0xFFFFFFFFFFFFFFFF),
    'SV': (-0x8000000000000000, 0x7FFFFFFFFFFFFFFF),
    'AT': (0, 0xFFFFFFFF),
}

#: The same, for the binary floating-point VRs, mapped to the `struct`
#: format the writer will pack with -- so the gate can ask the writer's
#: question rather than a paraphrase of it. `FD` is here for symmetry:
#: every Python `float` is a double, so it never declines, and leaving
#: it out would make the table read as though `FL` were the only float
#: VR.
_FLOAT_VR_PACK = {'FL': '<f', 'FD': '<d'}

#: The binary VRs a private bytes value can be written under, mapped to
#: the width of the word its value is a whole number of (PS3.5 6.2):
#: `OB` bytes, `OW` 16-bit words, `OL`/`OF` 32-bit, `OD`/`OV` 64-bit.
#: The width is the gate, and not a formality: pydicom 3.0.2 pads an odd
#: `OW` to even but writes an `OL` of 6 bytes or an `OD` of 12 as they
#: are, unpadded and without a word -- a non-conformant element that says
#: it is `OL`. Such a value does not fit, and is written `UN` with the
#: re-VR sentence naming it. `UN` is not here: it is never
#: recorded (`_record_private_vr`), and bytes under `UN` are what the
#: fallback writes anyway.
_BINARY_VR_WORD = {'OB': 1, 'OW': 2, 'OL': 4, 'OF': 4, 'OD': 8, 'OV': 8}

#: The VR names alone, derived rather than restated, so there is one
#: spelling of "which VRs are binary integers".
_INTEGER_VRS = frozenset(_INTEGER_VR_RANGE)
_FLOAT_VRS = frozenset(_FLOAT_VR_PACK)

#: Text VRs and the per-value character cap PS3.5 Table 6.2-1 gives
#: each. The cap is checked per *value*, never against a multi-valued
#: join -- the standard bounds each value, which is the same rule
#: `_fallback_multivalue` already applies.
_TEXT_VR_MAX = {
    'AE': 16, 'AS': 4, 'CS': 16, 'DA': 8, 'DS': 16, 'DT': 26,
    'IS': 12, 'LO': 64, 'LT': 10240, 'PN': 64, 'SH': 16, 'ST': 1024,
    'TM': 16, 'UI': 64,
}

#: The text VRs PS3.5 Table 6.2-1 leaves uncapped. Listed, not inferred
#: from absence in `_TEXT_VR_MAX`: "no cap recorded" is also what an
#: unknown VR and every binary VR look like, so reading absence as
#: "unbounded text" would accept a recorded VR this module knows nothing
#: about -- or, read the other way, reject `UC`.
_TEXT_VR_UNCAPPED = frozenset({'UT', 'UR', 'UC'})

#: The text VRs whose value multiplicity is fixed at 1, so a backslash
#: in the value is ordinary text rather than the value delimiter
#: (PS3.5 6.2). Every other text VR here is 1-n, where a backslash
#: re-splits the value on read. `UC` is the
#: one uncapped VR that is 1-n, which is why the two sets are not one.
_VM_ONE_TEXT_VRS = frozenset({'ST', 'LT', 'UT', 'UR'})

#: The text VRs whose value has a *format*, not only a length: a date, a
#: time, a datetime, a UID, an age. For these a value inside the cap can
#: still be no value of the VR -- `ANONYMIZED` is 10 characters, inside
#: TM's 16, and is no time -- and `_value_fits_vr` asks pydicom's own
#: `validate_value` about it. Without that, a TM, DT or UI a REPLACE had
#: emptied of meaning would keep its recorded VR with an invalid value,
#: while a DA (cap 8) happened to fall back.
_FORMAT_CHECKED_VRS = frozenset({'DA', 'DT', 'TM', 'UI', 'AS'})


def _value_fits_vr(value, vr: str) -> bool:
    """Can `value` be written under `vr` without changing what it says?

    The gate in front of a recorded private VR. A recorded VR is a fact
    about the value the source file carried; anonymisation, redaction or
    a `set_attr` can replace that value with one the VR no longer suits.
    Asked in the writer's terms: the type, then the range or the parse
    (DA, DT, TM, UI and AS also through pydicom's `validate_value`; an
    empty value passes), then the per-value character cap, which applies
    to a number's rendered text too. `bool` never fits a numeric VR. The
    character repertoire is not checked.

    Args:
        value: The value about to be written.
        vr (str): The VR recorded for this tag at ingest.

    Returns:
        bool: True when the pairing is safe to write. False sends the tag
        to `_fallback_encoding`, the path a tag with no recorded VR takes.
    """
    # A False here is never worse than no recorded VR at all. A wrong
    # True is, in one of two ways (pydicom 3.0.2):
    #
    # * A value `add_new` accepts and `Dataset` conversion then refuses --
    #   a non-numeric string under `IS` or `DS` -- raises inside `_merge`'s
    #   `try` and files a `DATA_LOSS` row for an element that would export
    #   perfectly well as `LO`. Being a short enough `str` is not enough
    #   for these two; the text has to name a number.
    # * A value both of those accept and `filewriter` then refuses -- an
    #   out-of-range integer under `US`, or a `float` too large for `FL`
    #   -- raises past `_merge`'s `try`, from `write_numbers`, and fails
    #   the whole file rather than the element: the trap
    #   `_fallback_encoding`'s docstring names, which a recorded VR must
    #   not reopen.
    #
    # The cap covers a number's rendered text (`_TEXT_VR_MAX` bounds `IS`
    # at 12 characters and `DS` at 16) because pydicom writes an
    # over-long one without a word. A format-checked value inside the cap
    # that names no date, time or UID is the conformant-looking and wrong
    # element this gate exists to refuse.
    #
    # The repertoire is deliberately not asked: a private `CS` an
    # anonymisation rule replaced with lower-case text keeps its recorded
    # VR, pydicom writes it with a warning, and the value is
    # byte-faithful -- nothing is lost. Checking it would need a per-VR
    # repertoire table, and the fallback's `LO` is not conformant for that
    # value either.
    #
    # `bool` is refused for every numeric VR before the `int` test, and
    # that ordering is the mechanism: `bool` is an `int` subclass, so
    # `True` under a private `US` would be written as `1`.
    if value is None:
        # Documentation, not behaviour: `None` already reached the
        # closing `return False` by matching no `isinstance` arm. It is
        # spelled out because a reader who finds the `v is None` branch
        # in `_merge` will come here to "clean it up" by widening this
        # function, and this is where the reason not to lives. Widening
        # it makes `_value_fits_vr([None, 'B'], 'LO')` true through the
        # list arm below, `add_new` accepts the list, and `filewriter`
        # raises past `_merge`'s try -- the whole file rather than the
        # element.
        #
        # Deleting this line, or flipping it to `True`, leaves every
        # test green, because the `None` branch in `_merge` runs first
        # and nothing else reaches here with a `None`. It is an
        # equivalent mutant on purpose; do not write a test around it.
        return False

    if isinstance(value, tuple):
        # A `tuple` is the one sequence shape `add_new` does not convert
        # to the element's multi-value form: it reaches `struct.pack` as
        # a tuple and fails the whole file with "required argument is
        # not an integer". Nothing in the pipeline produces one --
        # pydicom hands back `MultiValue`, the store hands back `list`
        # -- so this is a hand-`set_attr` shape, and `_fallback_multivalue`
        # accepts it. Declining here sends it there.
        return False

    if isinstance(value, (list, MultiValue)):
        # Every value of a multi-valued element must fit, and the VR
        # must be able to express multiplicity at all: writing two of
        # three vendor values is the disguised loss `_fallback_multivalue`
        # exists to refuse.
        if vr in _VM_ONE_TEXT_VRS:
            return False
        if vr == 'PN' and any(isinstance(a, str) and '\\' in a
                              for a in value):
            # #1014. A member holding a backslash is several Person
            # Names, so the list would be written as more names than it
            # holds, with no row. #951's split below is for a bare `str`
            # only, which is how `_pn_text` holds a source's several
            # names; a list member never is. Every other text VR already
            # refuses a backslash in a member through the `str` arm.
            # Declined here, the list takes the fallback, which refuses
            # the backslash too: one PRIVATE row, as under a recorded LO.
            return False
        return bool(value) and all(_value_fits_vr(a, vr) for a in value)

    if isinstance(value, (bytes, bytearray, memoryview)):
        # Bytes fit a binary VR whose words they are a whole number of:
        # the VR the source file read them with, recorded at
        # ingest. Everything else -- `UN`, any text or numeric VR, and a
        # ragged length pydicom would write under the binary VR without
        # a word -- takes the fallback, which writes `UN`.
        word = _BINARY_VR_WORD.get(vr)
        return word is not None and len(value) % word == 0

    if isinstance(value, bool):
        return False

    if isinstance(value, int):
        if vr in _INTEGER_VR_RANGE:
            low, high = _INTEGER_VR_RANGE[vr]
            return low <= value <= high
        # `IS` values arrive from pydicom as `IS`, an `int` subclass
        # whose text form is what gets written -- so the cap that bounds
        # that text bounds this too.
        return vr == 'IS' and len(str(value)) <= _TEXT_VR_MAX['IS']

    if isinstance(value, float):
        pack = _FLOAT_VR_PACK.get(vr)
        if pack is not None:
            try:
                struct.pack(pack, value)
            except (struct.error, OverflowError, ValueError):
                return False
            return True
        # `DSfloat` is a `float` subclass, same reasoning as `IS`, and
        # pydicom renders it with `str()` -- `str(1 / 3)` is 18
        # characters, two past what `DS` may carry.
        #
        # A non-finite float a caller set has no `DS` spelling (PS3.5
        # 6.2), and `_merge` drops it with a `DATA_LOSS` row under `DS`
        # (#723), so it is declined here and takes the fallback, which
        # writes its text under `LO`. A value read from a file carries its
        # `original_string`, and `_ds_text_that_fits` leaves those alone:
        # the same exemption here, so a source `inf` is written as it was
        # read, under `DS`, live or after a reopen alike.
        if vr != 'DS':
            return False
        if not getattr(value, "original_string", None) and not isfinite(value):
            return False
        return len(str(value)) <= _TEXT_VR_MAX['DS']

    if isinstance(value, str):
        if vr in _INTEGER_VRS or vr in _FLOAT_VRS:
            # pydicom raises from `filewriter` rather than from
            # `add_new`, so this would fail the export, not the element.
            return False
        if vr not in _TEXT_VR_MAX and vr not in _TEXT_VR_UNCAPPED:
            return False
        if vr == 'PN' and '\\' in value:
            # A recorded `PN` holding a backslash is the source's own
            # several Person Names: `_pn_text` holds every multi-valued PN
            # as one backslash-joined `str` (#937), never as a list, so
            # here the backslash is the value delimiter and the refusal
            # below would send a source value nothing replaced to `UT`,
            # with a WARNING row, and a re-ingest of that export would
            # record `UT` for good (#951). Each value must still fit by
            # itself. `PN` only: every other 1-n text VR holds a source's
            # several values as a list, so a backslash in a `str` under
            # one of those came from a `set_attr` or a REPLACE.
            return all(_value_fits_vr(part, vr) for part in value.split('\\'))
        if '\\' in value and vr not in _VM_ONE_TEXT_VRS:
            return False
        cap = _TEXT_VR_MAX.get(vr)
        if cap is not None and len(value) > cap:
            return False
        if vr in ('IS', 'DS') and value.strip():
            # `IS` and `DS` are text on the wire, but pydicom converts
            # them on the way in and raises for text that names no
            # number -- `ValueError: could not convert string to float`
            # -- which `_merge` catches and reports as data loss for an
            # element that would export as `LO` through the fallback. The
            # empty string is exempt: it is a conformant empty value and
            # pydicom writes it. `IS` goes one step further than `DS`,
            # because it takes the integer of what it parsed: `DS` of
            # `"nan"` writes, `IS` of `"nan"` raises `cannot convert
            # float NaN to integer` (pydicom 3.0.2).
            try:
                if vr == 'IS':
                    int(float(value))
                else:
                    float(value)
            except (TypeError, ValueError, OverflowError):
                return False
        if vr in _FORMAT_CHECKED_VRS:
            try:
                validate_value(vr, value, pydicom.config.RAISE)
            except ValueError:
                return False
        return True

    return False


def _is_routed(tag, is_root: bool, has_pixel_data: bool) -> bool:
    """Does something else in the pipeline carry this element's bytes?

    Args:
        tag: The pydicom `Tag` of the element being skipped.
        is_root (bool): True when the element sits directly on the
            instance, False when it sits inside a sequence item.
        has_pixel_data (bool): True when the instance also carries a
            top-level (7fe0,0010). Only the float pair reads this: the
            export prefers the sidecar array, so a float element beside
            Pixel Data is not carried by anything.

    Returns:
        bool: True if something else in the pipeline carries these bytes,
        so skipping them here loses nothing.
    """
    if tag in _FLOAT_PIXEL_TAGS:
        return is_root and not has_pixel_data
    if tag in _ROOT_ONLY_ROUTED_TAGS:
        return is_root
    return tag in _ROUTED_BINARY_TAGS


#: Modalities that must not export without pixel data. Two places
#: refuse to write a pixel-less file for one of these -- the missing
#: source-file guard and the float refusal below it -- and they must
#: agree: a float guard that set `arr = None` *after* the modality check
#: had passed would produce exactly the file that check exists to
#: prevent. One constant, consulted twice, makes them agree by
#: construction.
_IMAGE_MODALITIES = frozenset({"CT", "MR", "US", "DX", "CR",
                               "MG", "NM", "PT", "XA", "RF", "SC", "OT"})

#: How a `DATA_LOSS` audit entry is graded: PRIVATE and SIGNAL take
#: `validation_status` to REVIEW_REQUIRED, STANDARD does not. Written by
#: the emitter and stored on the audit row rather than re-derived.
#:
#: SIGNAL is acquired content that was in the source and is not in the
#: export: a discarded waveform multiplex group, or an icon dropped
#: because pixel data is redacted. Group parity cannot say that: both
#: live under standard tags, and neither is an annotation layer with a
#: defined home elsewhere, which is what makes an overlay routine. The
#: discriminator is what the loss *was*: STANDARD stays the scope for
#: routine standard-group drops (widening the grading test to STANDARD
#: would take every overlay with it).
LOSS_SCOPE_PRIVATE = "PRIVATE"
LOSS_SCOPE_STANDARD = "STANDARD"
LOSS_SCOPE_SIGNAL = "SIGNAL"

#: The scopes that cost a run its PASS. `generate_report` tests
#: membership here rather than naming scopes itself, so the
#: classification stays emitter-side: adding a scope means deciding, at
#: the emitter, whether it grades -- never teaching the report to
#: re-derive the answer from prose.
GRADED_LOSS_SCOPES = frozenset({LOSS_SCOPE_PRIVATE, LOSS_SCOPE_SIGNAL})


def loss_scope_for_tag(tag: str) -> str:
    """Classify a lost element for grading, by the parity of its group.

    Odd group is private, even is standard -- the same split the store
    already uses to decide where an attribute is written. A private loss
    grades the session `REVIEW_REQUIRED`; a standard one is listed but
    does not grade (`docs/analytics.md`).

    Args:
        tag (str): A `"gggg,eeee"` lowercase-hex tag.

    Returns:
        str: `LOSS_SCOPE_PRIVATE` or `LOSS_SCOPE_STANDARD`.

    Raises:
        ValueError: If `tag` is not in `"gggg,eeee"` form. Deliberately
            not caught: every caller holds a tag it has already parsed,
            so an unparseable one is a bug, and defaulting it to
            "standard" would silently downgrade a real loss.
    """
    group = int(tag.split(",")[0], 16)
    return LOSS_SCOPE_PRIVATE if group % 2 else LOSS_SCOPE_STANDARD


def _sequence_from_un_bytes(raw: bytes, tag, encoding) -> Optional[Sequence]:
    """Re-parse `UN` bytes as an implicit-VR sequence, or return None.

    Under Implicit VR Little Endian a private sequence has no VR on the
    wire and no dictionary entry, so pydicom resolves it to `UN` and
    hands back bytes, where the PHI scan (which walks `sequences`) cannot
    see its structure. This recovers the structure only when re-encoding
    the parsed sequence reproduces `raw` byte for byte. Never raises: a
    malformed private element must not fail an ingest.

    Args:
        raw (bytes): The element's value, exactly as pydicom handed it
            over.
        tag: The element's `Tag`. Used only to build the `DataElement`
            the re-encode needs; `write_sequence` writes the items, not
            the element header, so the tag never reaches the comparison.
        encoding: The enclosing dataset's character set, so text decodes
            the way it would have if pydicom had parsed the sequence
            itself.

    Returns:
        Optional[Sequence]: The parsed sequence, or None when `raw` does
        not start with the item tag, does not parse, leaves bytes unread,
        or does not re-encode to itself. On None the caller keeps the
        bytes.
    """
    # The byte-for-byte equality is the whole safety argument: the caller
    # replaces an attribute with a structure, and the equality proves the
    # two are the same bytes, so nothing is lost and nothing is guessed.
    # Three adversarial inputs get past `read_sequence` without raising
    # and without leaving bytes unread -- a garbage item length, an
    # undefined-length item with no delimiter, and an empty item followed
    # by vendor payload that happens to sit behind the item tag -- and all
    # three re-encode to something else. The last is why this is not
    # "parse and hope": it decodes to one empty item, and accepting it
    # would delete the payload.
    if not raw.startswith(_ITEM_TAG_LE):
        return None

    fp = DicomBytesIO(raw)
    # Set for symmetry and insurance, not because this parse needs them;
    # read this before deleting either line. `read_sequence` takes
    # implicitness and endianness as positional arguments and threads them
    # down itself; it consults NEITHER attribute on the stream. The one
    # place implicitness could be re-derived, `_is_implicit_vr` (pydicom
    # `filereader.py:336`), short-circuits at `:368-369` on `is_sequence`
    # before reading a byte, and `read_sequence` always passes
    # `is_sequence=True` from here. Set them wrong, or not at all, and this
    # parse is identical -- unless a pydicom release starts reading them,
    # which would silently refuse every vendor block if they were wrong.
    #
    # The `_tag_packer` AttributeError concerns the WRITE stream below,
    # not this read: the `is_little_endian` setter builds the packers
    # (`filebase.py:121-133`), and the `is_implicit_VR` setter only
    # type-checks and stores (`filebase.py:147-152`).
    fp.is_little_endian = True
    fp.is_implicit_VR = True
    try:
        parsed = read_sequence(fp, True, True, len(raw), encoding)
    except Exception:      # pylint: disable=broad-except
        # Deliberately broad. A malformed private element must not fail
        # an ingest -- the file is still readable and the bytes are
        # still exportable, so the caller keeps them and files a row.
        return None
    if fp.tell() != len(raw):
        return None

    # Before anything iterates the parsed datasets. `read_sequence`
    # returns raw elements and `write_sequence` writes their bytes back;
    # converting first would compare a re-encoding of converted values,
    # which is a different question and a weaker one.
    out = DicomBytesIO()
    # THIS is the load-bearing pair, and `is_implicit_VR` is
    # load-bearing in the way that is easiest to miss. It is not
    # required -- omit it and pydicom falls back to the datasets'
    # `original_encoding`, which the ones `read_sequence` just produced
    # happen to carry. It matters because a WRONG value is not an
    # error: explicit VR is a valid encoding, `write_sequence` succeeds,
    # the bytes differ from `raw`, the equality gate below returns None
    # for every sequence, and every private sequence is reported to users
    # as "unparseable" with no exception raised anywhere.
    # `is_little_endian` is the flag that raises outright, because
    # `write_tag` needs the `_tag_packer` its setter builds.
    #
    # Both names are public setters that emit no deprecation warning
    # under pydicom 3.0.2. Watch them on every pydicom bump: a
    # deprecated-to-removed setter here fails the same silent way.
    out.is_little_endian = True
    out.is_implicit_VR = True
    try:
        write_sequence(out, DataElement(tag, "SQ", parsed), encoding)
    except Exception:      # pylint: disable=broad-except
        return None
    return parsed if out.getvalue() == raw else None


#: Bytes per word of the wire VRs whose values are words wider than a byte
#: (PS3.5 6.2). `OB` is absent because it has no byte order; `UN` because
#: its word size is the one thing nobody knows.
_WORD_BYTES = {'OW': 2, 'OL': 4, 'OF': 4, 'OD': 8, 'OV': 8}

#: The elements whose word is one waveform sample, so whose width is
#: Waveform Bits Allocated (5400,1004) and not their wire VR's word: the
#: samples, the Channel Minimum and Maximum Value each channel states in
#: the same encoding, and the Waveform Padding Value the group states in it
#: (PS3.3 C.10.9.1). All four are `OB or OW` -- pydicom's own
#: `_AMBIGUOUS_OB_OW_TAGS` is this set -- and `OW` holds 32- and 64-bit
#: samples too, so a VR-keyed conversion reverses a 32-bit sample as two
#: 2-byte words and stores it wrong.
_SAMPLE_TAGS = frozenset({"5400,1010", "5400,0110", "5400,0112",
                          "5400,100a"})

#: Bytes per sample for each Waveform Bits Allocated PS3.5 8.3 allows:
#: "This Data Element defines the size of each waveform data sample within
#: the Waveform Data (5400,1010). Allowed Values are 8, 16, 32 and 64
#: bits." Anything else, absence included, has no width to convert by.
#: 8 is here at one byte a word, so an 8-bit sample converts to itself and
#: draws no row: a byte has no order.
_SAMPLE_BYTES = {8: 1, 16: 2, 32: 4, 64: 8}

#: The other `OB or OW` containers whose word a sibling declares, keyed on
#: the element number inside the repeating groups 5000-501E: `(sibling
#: element, its name, bytes per declared value)`. Both are retired, and a
#: fixed 2-byte word is right for only one enumerated value each:
#:
#: * Curve Data (50xx,3000) takes its width from Data Value Representation
#:   (50xx,0103), whose Enumerated Values PS3.3-2004 C.10.2.1.2 gives as
#:   0 unsigned short, 1 signed short, 2 floating point single, 3 floating
#:   point double, 4 signed long.
#: * Audio Sample Data (50xx,200C) takes its width from Audio Sample Format
#:   (50xx,2002), whose Enumerated Values PS3.3-2004 Table C.10-3 gives as
#:   0 "16 bit 2's complement" and 1 "8 bit 2's complement".
_WIDTH_SIBLINGS = {
    0x3000: (0x0103, "Data Value Representation", {0: 2, 1: 2, 2: 4, 3: 8,
                                                   4: 4}),
    0x200C: (0x2002, "Audio Sample Format", {0: 2, 1: 1}),
}


def _width_sibling(tag: str):
    """`(element, name, widths)` if `tag` is a 50xx width-by-sibling container.

    Even groups 5000-501E only; a private 5001-501F element is converted
    by its VR like any other private one.

    Args:
        tag (str): `"gggg,eeee"`.

    Returns:
        The `_WIDTH_SIBLINGS` entry, or None for every other tag.
    """
    # PS3.5 7.6: "Repeating Groups shall only be allowed in the even Groups
    # (6000-601E,eeee) and even Groups (5000-501E,eeee) cases", and its
    # note adds that private groups 5001-501F "may still be used, but there
    # is no implication of repeating semantics, nor any implied shadowing
    # of the standard repeating groups". So `5001,3000` is a private
    # element whose meaning is its vendor's, `5001,0103` is not Data Value
    # Representation, and reading a sibling there would be wrong twice
    # over, in the bytes and in the row that names an attribute the
    # standard says cannot be there.
    group, element = (int(part, 16) for part in tag.split(","))
    if 0x5000 <= group <= 0x501E and not group % 2:
        return _WIDTH_SIBLINGS.get(element)
    return None


def _declared_width(ds: Any, tag: str):
    """What the width sibling of a 50xx container declares, if anything.

    Read from the dataset holding the element, because that is where the
    curve and audio modules put it: both are top-level modules, and the
    repeating group ties the pair together, so a second curve in 5002
    declares its own width.

    Args:
        ds: The dataset holding `tag`.
        tag (str): `"gggg,eeee"`.

    Returns:
        The sibling's value as an `int`, or None when `tag` has no width
        sibling, or the sibling is absent, or its value is not one number
        (a `MultiValue` cannot key the width table; `bool` is refused
        because it is an `int` no enumeration means).
    """
    # Both call sites ask only for a big-endian source: this walk sees
    # every retained element of every file, and a little-endian value is
    # returned untouched before the width is looked at, so asking on that
    # path would cost a tag split and two `int()` calls per element for an
    # answer nothing reads.
    rule = _width_sibling(tag)
    if rule is None:
        return None
    elem = ds.get(Tag(int(tag[:4], 16), rule[0]))
    value = getattr(elem, "value", None)
    return value if isinstance(value, int) and not isinstance(value, bool) \
        else None


def _little_endian_words(value: bytes, word: int) -> bytes:
    """`value` with every whole `word`-byte word reversed; a ragged tail kept.

    Unsigned views, whatever the VR: reversing a word's bytes does not
    depend on what the word means, floats included.
    """
    whole = len(value) // word * word
    swapped = np.frombuffer(value, dtype=f">u{word}", count=whole // word)
    return swapped.astype(f"<u{word}").tobytes() + value[whole:]


def _stored_byte_order(value, vr, tag, path, big_endian, unconverted,
                       waveform_bits=None, declared=None):
    """A retained binary value as the graph holds it: little-endian.

    A value read from a big-endian dataset is converted to little-endian
    words of the width its VR (or, for waveform samples and the 50xx
    containers, its declared sample width) gives. What cannot be
    converted whole is recorded in `unconverted`; nothing is dropped.

    Args:
        value: The value as read. Anything but a non-empty bytes-like
            value is returned untouched. `bytes`, `bytearray` and
            `memoryview` are all converted.
        vr (str): The element's VR as pydicom holds it.
        tag (str): `"gggg,eeee"`.
        path (tuple): The item path, for the row.
        big_endian (bool): Whether the dataset holding the element was read
            big-endian. False is a no-op, whatever the value.
        unconverted (list or None): Collects `(kind, path, tag, vr, length,
            word)` for what could not be converted whole; `kind` is
            `"un"`, `"ragged"`, `"no-bits"`, `"ob"`, `"no-width"`,
            `"bad-width"` or `"ob-value"`, and the last slot carries
            whatever that kind's row needs -- a word size, the bits a
            waveform declared, or the width sibling's name with its width.
            See `_byte_order_words`.
        waveform_bits (Optional[int]): Waveform Bits Allocated of the
            enclosing Waveform Sequence item, read only for `_SAMPLE_TAGS`.
        declared (Optional[int]): What this element's width sibling
            declares, for the two 50xx containers that have one
            (`_declared_width` reads it). Ignored for every other tag.

    Returns:
        The value as the graph should hold it: `bytes`, converted, for
        every value the source's byte order applies to.
    """
    # The graph's contract, not the source's. `_merge` writes these bytes
    # verbatim under a little-endian syntax, and the sidecar's waveform
    # samples are read with `<` by `decode_samples` and written back
    # verbatim by both exporters -- so bytes left big-endian would be
    # exported with every word reversed, `verify_readback` passing, and
    # nothing saying so. The conversion is here, at ingest, because this
    # is the last place that knows both facts it needs: the source's byte
    # order (pydicom's `original_encoding`) and the wire VR. A recorded
    # private VR labels words this conversion has already put in
    # little-endian order.
    #
    # All three bytes-like types are converted so that which one a
    # refactor of `_process_safe` hands over cannot turn the conversion
    # off.
    #
    # The type test before the emptiness test: this sees every value the
    # walk retains, and the truth of an array-like is an exception.
    if not big_endian or not isinstance(
            value, (bytes, bytearray, memoryview)) or not len(value):
        return value
    value = bytes(value)
    if tag in _SAMPLE_TAGS:
        # Keyed on the tag before the VR: a sample is as wide as the
        # waveform says, whatever word its wire VR implies -- except `OB`,
        # which PS3.5 6.2 gives no byte order at all, so nothing the
        # waveform declares can establish one.
        # An 8-bit sample is a byte either way, and converts to itself.
        word = (_SAMPLE_BYTES.get(waveform_bits)
                if isinstance(waveform_bits, int) else None)
        if vr == 'OB' and word not in (None, 1):
            if unconverted is not None:
                unconverted.append(
                    ("ob", path, tag, vr, len(value), waveform_bits))
            return value
        if word is None:
            if unconverted is not None:
                unconverted.append(
                    ("no-bits", path, tag, vr, len(value), None))
            return value
    elif _width_sibling(tag) is not None:
        # A second width-by-sibling rule, for the two other `OB or OW`
        # containers whose word its VR does not give: the retired Curve
        # Data and Audio Sample Data. Nothing is converted unless the
        # sibling names a width the length is made of, because a width
        # that does not divide the length is one of the two being wrong.
        sibling, name, widths = _width_sibling(tag)
        named = f"{name} ({tag[:4]},{sibling:04x})"
        word = widths.get(declared)
        if vr == 'OB' and word not in (None, 1):
            if unconverted is not None:
                unconverted.append(
                    ("ob-value", path, tag, vr, len(value), (named, word)))
            return value
        if word is None:
            if unconverted is not None:
                unconverted.append(
                    ("no-width", path, tag, vr, len(value), named))
            return value
        if len(value) % word:
            if unconverted is not None:
                unconverted.append(
                    ("bad-width", path, tag, vr, len(value), (named, word)))
            return value
    elif vr in _WORD_BYTES:
        word = _WORD_BYTES[vr]
    else:
        if vr == 'UN' and unconverted is not None:
            unconverted.append(("un", path, tag, vr, len(value), None))
        return value
    if len(value) % word and unconverted is not None:
        unconverted.append(("ragged", path, tag, vr, len(value), word))
    return _little_endian_words(value, word)


def populate_attrs(ds: Any, item: "DicomItem", dropped: list = None,
                   is_root: bool = True, unscanned: list = None,
                   nested: list = None, path: tuple = (),
                   unconverted: list = None, waveform_bits=None,
                   ambiguous: list = None):
    """Populate a DicomItem's attributes and sequences from a pydicom Dataset.

    A module-level function so it pickles into workers. Handles sequences
    recursively (`process_sequence`) and records each retained private
    element's VR (`_record_private_vr`).

    Pixel Data, the float pixel pair and Waveform Data are left to
    `ingest_worker`, which writes them to the sidecar (`_is_routed`); the
    Extended Offset Table pair and the encapsulated stream's total length
    are skipped as indices into those bytes (`_DERIVED_PIXEL_INDEX_TAGS`).
    Every other bulk value -- private vendor blocks, Overlay Data, the
    palette LUTs, and the `UN` spelling all of them take under Implicit VR
    -- is retained at or below its tag's limit (`_retention_limit_for`:
    `BINARY_RETENTION_MAX_BYTES`, or `LUT_RETENTION_MAX_BYTES` for the
    pixel lookup tables, #902) and dropped above it, whatever its wire VR. A retained value in words wider than a
    byte, read from a big-endian dataset, is stored little-endian (see
    `_stored_byte_order`); an `OB` value is never converted. A private
    data element whose VR the file did not state -- Implicit VR, or
    Explicit VR `UN` -- is held as `UN` with the file's bytes, whatever
    pydicom's private dictionary names for its creator
    (`_vr_unstated_private`, #740). A private
    `UN` value that re-parses byte-exactly as a sequence
    (`_sequence_from_un_bytes`) is stored as a sequence, not an attribute.

    Args:
        ds: The pydicom Dataset or Sequence Item.
        item (DicomItem): The Isocenter item to populate.
        dropped (list, optional): Collects `(tag, vr)` for every
            unrouted element that is dropped -- a bulk value over
            `BINARY_RETENTION_MAX_BYTES`, or an unrouted member of group
            7fe0 -- so the caller can report them.
        is_root (bool): True when `ds` is the instance itself, False when
            it is a sequence item. Only (7fe0,0010) and the float pair
            read it: they are routed to the sidecar at the top level and
            nowhere one level down. Defaults True.
        unscanned (list, optional): Collects `(tag, byte_length)` for
            every retained private `UN` value that begins with the item
            tag and did not verify as a sequence, so the caller can report
            a value the PHI scan could not open. Nothing was lost -- the
            bytes stay in `attributes` and are exported.
        nested (list, optional): Collects `(path, tag, vr, enclosing_ds)`
            for every nested (7fe0,0010) -- an Icon Image Sequence item's
            own Pixel Data and the like -- so `ingest_worker` can decode it
            into the sidecar. When it is not None such an element goes
            here *instead of* into `dropped`, and the caller appends the
            ones it could not decode. Left None, nested Pixel Data goes to
            `dropped`.
        path (tuple): The `iter_item_tree` route from the instance to
            `ds`: a tuple of `(sequence_tag, index)` steps, empty at the
            root. `nested` and `unconverted` read it; it is what becomes
            the blob kind's path segment, and it is the same shape
            `PhiFinding.entity_path` and `resolve_item_path` already use.
        unconverted (list, optional): Collects `(kind, path, tag, vr,
            length, word)` for each value from a big-endian dataset that
            could not be converted to little-endian whole: a `UN` value,
            whose word size is unknown; a length that is not a whole
            number of words, whose whole words are converted; a sample
            with no usable Waveform Bits Allocated. Nothing is lost, so it
            is not `dropped`. None records nothing; the conversion happens
            either way.
        waveform_bits (Optional[int]): Waveform Bits Allocated (5400,1004)
            of the nearest enclosing Waveform Sequence item, for a Channel
            Minimum or Maximum Value inside its Channel Definition
            Sequence. Set here when `ds` is itself a Waveform Sequence
            item and forwarded below it.
        ambiguous (list, optional): Collects `(path, tag, values)` for
            every standard `US or SS` element read under Implicit VR, with
            no Pixel Representation anywhere in its chain, holding a value
            at or above 32768 -- held unsigned where a signed reading
            differs (#700). None records nothing.
    """
    # `nested` rather than appending to both lists and reconciling by
    # count: reconciling works only while one icon's `(tag, vr)` entry is
    # indistinguishable from another's. Do not teach `_is_routed` to return
    # True for a nested (7fe0,0010) instead: an icon that fails to decode
    # would then be reported as routed and its loss row would vanish.
    # Routing and reporting come from one place, the code that knows
    # whether the bytes were carried.
    #
    # `is_root` defaults True for direct callers that hand this a bare
    # sequence item; they pass no `dropped`, so the flag reaches nothing
    # for them.
    #
    # The retention rule keys on size, not VR, so the outcome does not
    # depend on the source's transfer syntax.

    # The wire VRs whose values are bulk bytes. Membership routes an
    # element to the size gate below rather than deciding its fate: an
    # unrouted value at or below BINARY_RETENTION_MAX_BYTES is retained
    # whatever its VR, and one above it is dropped with a DATA_LOSS row
    # whatever its VR. `UN` is deliberately not a member -- a `UN` value
    # may be a disguised implicit-VR sequence and must get the recovery
    # attempt first; its blob fallback takes the same size gate further
    # down. Do not assume `UN` values are small: under Implicit VR every
    # private element is `UN`, megabyte blobs included.
    #
    # `OV` is a member (#735). Left out, an Explicit VR private `OV` over
    # the threshold took the generic arm, which has no size gate, and was
    # kept and exported while its Implicit VR twin (`UN`) and an `OD` of
    # the same size were dropped: the transfer-syntax dependence #151
    # removed for every other binary VR. One side effect, harmless: a
    # zero-length `OV` is now held as `b""` rather than None, and
    # `_merge` writes both as a zero-length element.
    BINARY_VRS = {'OB', 'OW', 'OF', 'OD', 'OL', 'OV'}

    # Read once, not per element: the float pair's exemption depends on
    # whether this instance also carries Pixel Data, and `in` on a
    # Dataset is a lookup rather than a scan.
    has_pixel_data = is_root and "PixelData" in ds

    # The enclosing dataset's character set, so text inside a re-parsed
    # sequence decodes the way it would have if pydicom had parsed the
    # sequence itself. The gate compares raw bytes, so this cannot
    # change whether a value parses -- only how its text reads.
    #
    # Keep the `getattr` default. The direct callers that hand this a
    # bare sequence item do pass `Dataset`s, which carry
    # `_character_set`, but the default is what makes the line true for
    # any `ds` this function is ever handed, and `ds._character_set`
    # would not be. Both shapes the attribute returns are valid
    # `encoding` arguments -- a bare `Dataset` gives `'iso8859'`, one
    # with a Specific Character Set gives `['latin_1']` -- so no
    # normalization is needed; do not add any.
    encoding = getattr(ds, "_character_set", default_encoding)

    # Per dataset, not per file: pydicom stamps `original_encoding` on
    # every item it reads, and a sequence rebuilt from `UN` bytes is
    # little-endian whatever the file was. A bare `Dataset` says
    # (None, None) and is left as it is -- which is why this is `is False`
    # and not `is not True`: the waveform and Murmur tests hand this a
    # hand-built item whose bytes are already little-endian.
    big_endian = getattr(ds, "original_encoding", (None, None))[1] is False
    # And whether it was read under Implicit VR, where no element's VR was
    # on the wire. pydicom's default
    # `replace_un_with_known_vr` still hands back a dictionary VR for a
    # private element whose creator it knows -- `SIEMENS CSA HEADER`
    # (0029,xx10) reads `OB`, `TOSHIBA_MEC_MR3` (700D,xx90) `OF` -- which
    # is pydicom's guess, not the file's statement, so a binary value's VR
    # is not recorded from such a dataset. (The loop below does not let
    # pydicom make that guess for a raw element at all, #740; this is for
    # one already converted.) `is True`, for the reason the
    # line above is `is False`: a bare `Dataset` says (None, None).
    implicit = getattr(ds, "original_encoding", (None, None))[0] is True

    # A Waveform Sequence item is where the sample width lives; its
    # Channel Definition items, one level down, hold samples in that width
    # and no width of their own. Everything below it inherits.
    if path and path[-1][0] == "5400,0100":
        waveform_bits = getattr(ds, "WaveformBitsAllocated", None)

    # Over the tags, not `for elem in ds`: `Dataset.__iter__` is a
    # generator over `self[tag]`, so an element whose read raises ends the
    # walk and refuses the whole file (see `_read_element`). `sorted`
    # because that is exactly what `__iter__` does -- `item.attributes`
    # keeps its insertion order for a hand-built dataset too, by
    # construction rather than by the accident of a file read's `_dict`
    # already being in tag order.
    for tag_key in sorted(ds.keys()):
        # A private element whose VR the file did not state is held as the
        # file's bytes, `UN`, whatever pydicom's private dictionary says
        # of its creator (#740). Asked of the raw element, before anything
        # converts it: `ds[tag]` is where pydicom relabels and decodes, and
        # where a length that does not fit the dictionary's VR refused the
        # whole file. From here it is the `UN` path an unknown creator's
        # element has always taken: the sequence re-parse, the size gate,
        # no recorded VR, and `UN` at export.
        #
        # Never by toggling `pydicom.config.replace_un_with_known_vr`: it
        # is process-global, ingest runs on threads under a free-threaded
        # build, and `_standard_un_decoded` relies on it for standard tags.
        #
        # `keep_deferred=True`, and it is not about deferred reads: without
        # it `get_item` reads and converts any raw element whose value is
        # None, which is every zero-length one. That relabels an empty
        # private element after all, and raises here, outside
        # `_read_element`'s handling, for an empty LUT Data with no
        # descriptor.
        raw = ds.get_item(tag_key, keep_deferred=True)
        if _vr_unstated_private(raw):
            # pydicom hands back None for a zero-length `UN` it converts;
            # kept, so an unknown creator's empty element is held exactly
            # as before. By the length, never by `raw.value is None`: a
            # deferred value is None too, and `_vr_unstated_private` has
            # already left that one to pydicom.
            elem = DataElement(raw.tag, "UN", None if raw.length == 0
                               else bytes(raw.value))
        else:
            elem = _read_element(ds, tag_key, not big_endian)
        if elem.tag.group == 0x7fe0:
            # The whole group is skipped, not only its binary VRs:
            # (7fe0,0001) and (7fe0,0002), the Extended Offset Table pair,
            # are `OV` and would otherwise land in `attributes`. The skip
            # is recorded as a loss unless the bytes are carried
            # elsewhere, or are an index into bytes that are.
            if (nested is not None and not is_root
                    and elem.tag == _NESTED_PIXEL_DATA_TAG):
                # Carried, or reported by the caller -- never both, and
                # never neither. The enclosing `ds` travels rather
                # than the element because pydicom cannot decode a sequence
                # item's pixel data without the file's Transfer Syntax UID:
                # `icon.pixel_array` raises `AttributeError: Unable to
                # decode the pixel data as the dataset's 'file_meta' has no
                # (0002,0010) 'Transfer Syntax UID'`. The decode borrows it
                # from the enclosing dataset, microseconds later, in this
                # same worker -- so nothing pydicom-shaped crosses a
                # process boundary.
                nested.append(
                    (path, f"{elem.tag.group:04x},{elem.tag.element:04x}",
                     elem.VR, ds))
                continue
            if (dropped is not None
                    and elem.tag not in _DERIVED_PIXEL_INDEX_TAGS
                    and not _is_routed(elem.tag, is_root, has_pixel_data)):
                dropped.append(
                    (f"{elem.tag.group:04x},{elem.tag.element:04x}", elem.VR))
            continue
        if elem.VR in BINARY_VRS:
            # Routed first: (5400,1010) is pulled out and written to the
            # sidecar by `ingest_worker` before this runs, so it is
            # neither lost nor retainable here -- holding it in
            # `attributes` as well would put the samples in two places
            # with two answers. Group 7fe0 never gets here at all; the
            # group check above takes it. Reporting either would put a
            # DATA_LOSS entry in the record of every image and every
            # waveform ever ingested, which is how a compliance trail
            # becomes noise.
            if _is_routed(elem.tag, is_root, has_pixel_data):
                continue

            # Unrouted binary keys on SIZE, not on VR: at or below the
            # threshold the value is retained on the graph -- so
            # `remove_private_tags=False` can keep a small explicit-VR
            # vendor blob, and the outcome does not depend on the
            # transfer syntax, because the implicit-VR spelling of the
            # same element (`UN`, gated below) takes the same rule.
            # Above it, DATA_LOSS: Overlay Data (`OW`, standard, routed
            # nowhere) and the megabyte private blocks vanish loudly,
            # whatever their group. The pixel lookup tables meet their own,
            # higher limit here and at the `UN` gate (#902).
            value = elem.value
            if value is None:
                # A zero-length element. Nothing to lose and nothing to
                # weigh; retained as empty bytes so it round-trips.
                value = b""
            b_tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
            if isinstance(value, (bytes, bytearray, memoryview)) \
                    and len(value) <= _retention_limit_for(b_tag):
                item.set_attr(b_tag, _stored_byte_order(
                    bytes(value), elem.VR, b_tag, path, big_endian,
                    unconverted, waveform_bits,
                    _declared_width(ds, b_tag) if big_endian else None))
                # A retained private value keeps the VR it was read with,
                # so the export can write it under that VR. Only
                # here, where the value is kept: a dropped one records
                # nothing.
                _record_private_vr(item, b_tag, elem, implicit)
                continue
            if dropped is not None:
                dropped.append(
                    (f"{elem.tag.group:04x},{elem.tag.element:04x}", elem.VR))
            continue  # Skip binary blobs over the retention threshold

        tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"

        # A private sequence under Implicit VR arrives here as `UN`
        # bytes, because the transfer syntax carries no VR and the
        # standard dictionary has no entry. Restore the
        # structure so the PHI scan can walk it -- and only when the
        # parse is proven byte-exact; see `_sequence_from_un_bytes`.
        #
        # The tag then lives in `sequences` and *not* in `attributes`,
        # which is what the Explicit VR ingest of the same file
        # produces. Keeping both would put the same tag through
        # `_merge` and `_merge_sequences`, whose order would decide
        # whether the export carried the remediated sequence or the
        # original bytes.
        #
        # Odd group only. A standard tag resolves its VR from the
        # dictionary with no dataset present, so an even-group element
        # does not reach `UN` by this route; an even-group `UN` means a
        # writer chose it explicitly, which is a different population.
        #
        # The `startswith` here is not a duplicate of the one inside
        # `_sequence_from_un_bytes`, and folding the two together
        # silently widens the report: this one separates "not a
        # candidate" -- every ordinary vendor blob, which falls through
        # to the generic arm -- from "candidate that failed
        # verification", which is the only thing that earns a row.
        if (elem.VR == 'UN' and elem.tag.group % 2 == 1
                and isinstance(elem.value, (bytes, bytearray, memoryview))):
            raw = bytes(elem.value)
            if raw.startswith(_ITEM_TAG_LE):
                parsed = _sequence_from_un_bytes(raw, elem.tag, encoding)
                if parsed is not None:
                    # Propagate Pixel Representation into the re-parsed
                    # items, as pydicom's own `SQ` read does
                    # (`Dataset._set_pixel_representation`) and
                    # `read_sequence` does not. Without it an item's
                    # `US or SS` element never sees a root's 1: a signed
                    # -5 read as 65531, and `_read_element`'s `[ds]` would
                    # not be the whole chain on this route. Every
                    # item is stamped, because pydicom reads an item's own
                    # Pixel Representation before `_pixel_rep` wherever it
                    # reads either, so a declared one still wins; and
                    # deeper sequences inherit from the stamp, since
                    # pydicom propagates from each item's `_pixel_rep`
                    # and this branch does from each `ds`'s. The value is
                    # copied unconverted, as pydicom copies it: its arm
                    # compares the raw value, so a malformed `[1, 0]` reads
                    # signed in a standard sequence; do not convert it here:
                    # `int()` on it -- `_pixel_representation` -- raises
                    # `TypeError` and refuses the file.
                    rep = getattr(ds, "PixelRepresentation", None)
                    if rep is None:
                        rep = getattr(ds, "_pixel_rep", None)
                    if rep is not None:
                        for parsed_item in parsed:
                            parsed_item._pixel_rep = rep
                    process_sequence(tag, parsed, item, dropped, unscanned,
                                     nested=nested, path=path,
                                     unconverted=unconverted,
                                     waveform_bits=waveform_bits,
                                     ambiguous=ambiguous)
                    continue
                if (unscanned is not None
                        and len(raw) <= BINARY_RETENTION_MAX_BYTES):
                    # Only when the bytes will actually be retained: the
                    # SCAN_GAP row says "ingested verbatim; the PHI scan
                    # could not open it", and a candidate the size gate
                    # below is about to drop gets a DATA_LOSS row
                    # instead -- one row per element, each telling the
                    # truth.
                    unscanned.append((tag, len(raw)))
                # Falls through: the bytes stay in `attributes` and are
                # exported as they are.

        # A standard element read as `UN` over 0xFFFF bytes, decoded under
        # its dictionary VR (#692). An Explicit VR writer must spell a long
        # US or FD list that way (PS3.5 6.2.2) -- this library's own
        # compressed export does -- and pydicom decodes such a `UN` only up
        # to 0xFFFF bytes, so without this the gate below dropped it, and
        # this library could not re-ingest its own output. Decoded, it takes
        # the generic arm, which has no size gate, exactly as the Implicit
        # VR source of the same value did. Even group only: a private tag
        # has no dictionary VR, and keeps the gate. Little-endian only: a
        # `UN` value's bytes follow the file's byte order, and the decode
        # reads them as Implicit VR Little Endian.
        if (elem.VR == 'UN' and elem.tag.group % 2 == 0 and not big_endian
                and isinstance(elem.value, (bytes, bytearray, memoryview))
                and len(elem.value) > BINARY_RETENTION_MAX_BYTES):
            decoded = _standard_un_decoded(elem, encoding)
            if decoded is not None:
                elem = decoded

        # The `UN` half of the size rule. A proven sequence was
        # taken structurally above and is exempt -- structure is
        # resolved, not weighed, and a sequence's encoded length is the
        # one place the two transfer syntaxes genuinely differ. What
        # reaches here as `UN` bytes is a blob, and it takes exactly the
        # gate the `BINARY_VRS` arm applies: retained at or below
        # `BINARY_RETENTION_MAX_BYTES`, dropped with a DATA_LOSS row
        # above it, so the implicit-VR spelling of a megabyte private
        # blob is treated exactly as its explicit-VR twin.
        if (elem.VR == 'UN'
                and isinstance(elem.value, (bytes, bytearray, memoryview))
                and len(elem.value) > _retention_limit_for(tag)):
            if dropped is not None:
                dropped.append((tag, 'UN'))
            continue

        if elem.VR == 'SQ':
            process_sequence(tag, elem, item, dropped, unscanned,
                             nested=nested, path=path,
                             unconverted=unconverted,
                             waveform_bits=waveform_bits,
                             ambiguous=ambiguous)
        elif elem.VR == 'PN':
            # A `str`, not pydicom's `PersonName`, for pickle safety.
            item.set_attr(tag, _pn_text(elem.value))
            _record_private_vr(item, tag, elem)
        else:
            # `UN` lands here, not in the `BINARY_VRS` arm.
            item.set_attr(tag, _stored_byte_order(
                _process_safe(elem.value), elem.VR, tag, path, big_endian,
                unconverted, waveform_bits,
                _declared_width(ds, tag) if big_endian else None))
            _record_private_vr(item, tag, elem, implicit)
            # `implicit` is this dataset's own: an item `_sequence_from_un_bytes`
            # rebuilt is read by `read_sequence` as Implicit VR Little
            # Endian and carries `original_encoding` (True, True) in
            # pydicom 3.0.2, measured, so nothing is carried down for it.
            if ambiguous is not None and implicit:
                held = _held_unsigned_without_a_declarer(elem, ds)
                if held:
                    ambiguous.append((path, tag, held))


def _vr_unstated_private(raw) -> bool:
    """Whether `raw` is a private data element whose VR the file did not state (#740).

    True for an element pydicom has not yet converted, in an odd group at
    element 0x1000 or above, of defined length, whose wire VR is absent
    (Implicit VR) or `UN` (Explicit VR; PS3.5 6.2.2, "VR unknown"), and
    whose value is in hand (not deferred).

    Args:
        raw: What `Dataset.get_item` returned: a `RawDataElement` until
            something reads the element, a `DataElement` after.

    Returns:
        bool: Whether to hold the element as `UN` bytes.
    """
    # Each clause is a population left to pydicom, and why:
    #   - already converted: nothing here un-reads it, so it keeps the
    #     reading it had before #740. That direction refuses no file that
    #     was not refused before; `_record_private_vr`'s Implicit VR gate
    #     is still behind it.
    #   - a private creator (element below 0x1000): pydicom reads it `LO`
    #     with no dictionary, and every private block depends on it.
    #   - a standard tag: its VR is the standard dictionary's, not a
    #     vendor's guess.
    #   - a stated VR: the file's own statement, recorded and written.
    #   - undefined length: a sequence on the wire, which pydicom parses as
    #     one for every creator.
    #   - a deferred value (None, under a length that is not zero): the
    #     bytes are not in hand. No read in this package passes
    #     `defer_size`; one that did would otherwise have a long value
    #     taken for an empty one, with no row. Left to pydicom, which reads
    #     it from the file, like an element already converted.
    return (isinstance(raw, RawDataElement)
            and raw.tag.group % 2 == 1
            and raw.tag.element >= 0x1000
            and raw.VR in (None, "UN")
            and raw.length != 0xFFFFFFFF
            and (raw.value is not None or raw.length == 0))


def _read_element(ds, tag, little_endian=True):
    """`ds[tag]`, or the element whose ambiguous VR pydicom could not resolve.

    pydicom resolves an ambiguous VR when an element is *read*, and raises
    `AttributeError` where the deciding sibling is absent from the nearest
    dataset: LUT Data in a LUT with no LUT Descriptor, or a `US or SS`
    element in a sequence item carrying Pixel Data where nothing declares
    Pixel Representation, under Implicit VR or carried as `UN`. For such an
    element this returns it with a concrete VR chosen by the export's own
    rule (`_resolve_one_ambiguous_vr`), so the graph holds what the Explicit
    VR twin of the file would hold. No audit row is written here; the
    export resolves again and writes its `WARNING` row.

    An IS element whose text pydicom reads as an infinite float (`inf`,
    `-inf`, `1e400`) raises `OverflowError` inside pydicom's own read, even
    in its default reading mode. Such an element is returned holding the
    file's text as a `str`, as pydicom holds an IS it cannot convert
    (`ab12cd`), so the file is ingested and the export drops that one
    element with a `DATA_LOSS` row (#870).

    Args:
        ds: The pydicom `Dataset` holding the element.
        tag: The element's tag, as `Dataset.__getitem__` accepts it.
        little_endian (bool): The source's byte order, for converting a
            `US or SS` byte value. Defaults to True.

    Returns:
        DataElement: The element, its VR resolved when pydicom could not.

    Raises:
        AttributeError: Any `AttributeError` from `ds[tag]` other than an
            unresolved ambiguous VR, which refuses the file.
        TypeError: Any `TypeError` from `ds[tag]` other than an unresolved
            ambiguous VR (#703), which refuses the file.
        OverflowError: From an element whose VR is not IS.
    """
    # `__getitem__` stores the converted element *before* it resolves the
    # VR, so `get_item` returns the file's bytes under the ambiguous VR.
    # Should pydicom reverse that order, `get_item` returns the raw element
    # (VR None under Implicit VR), the VR check re-raises, and the file is
    # refused loudly. Checked by VR, not by message: matching pydicom's
    # wording would break on a rephrase.
    #
    # `TypeError` is #703: pydicom's LUT Data rule is
    # `ds.LUTDescriptor[0] == 1`, and a descriptor that is present but
    # empty reads as None, one holding a single value as an int, so the
    # subscript raises `TypeError` where an absent descriptor raises
    # `AttributeError`. pydicom's own wrapper re-raises only the latter.
    # The gate below is the same for both, and it is what keeps a
    # `TypeError` out of any other element's read a refusal of the file.
    try:
        return ds[tag]
    except (AttributeError, TypeError):
        elem = ds.get_item(tag)
        if str(elem.VR) not in AMBIGUOUS_VR:
            raise
    except OverflowError:
        # #870. pydicom's `IS()` falls through to `int(float(text))`, which
        # raises for an infinite value; its validation mode does not catch
        # it. Keyed on the VR, never on pydicom's message. Under Implicit
        # VR the raw element carries no VR, so the dictionary's is read;
        # a private tag has none and re-raises.
        raw_elem = ds.get_item(tag)
        vr = raw_elem.VR
        if vr is None:
            try:
                vr = dictionary_VR(Tag(tag))
            except KeyError:
                vr = None
        if vr != "IS" or not isinstance(raw_elem.value, (bytes, bytearray)):
            raise
        # The file's text, as a `str`, which is how pydicom already holds
        # an IS it cannot convert. `validation_mode=IGNORE` rather than
        # `catch_warnings`: on 3.12 that mutates the process-global
        # filters, and ingest runs on threads under 3.14t. The export
        # cannot write it as IS either (`add_new` raises the same
        # `OverflowError` inside `_merge`'s per-element `try`), so it is
        # dropped there with one `DATA_LOSS` row, exactly as an IS of
        # `ab12cd` is.
        text = bytes(raw_elem.value).decode("ascii", "replace").strip(" \x00")
        return DataElement(Tag(tag), "IS", text, already_converted=True,
                           validation_mode=pydicom.config.IGNORE)
    # Outside the `try`, so a failure here is not reported "during
    # handling of" pydicom's.
    #
    # The export pass's own rule, not a second table (`_numeric_arm`
    # names that trap). LUT Data, now `OW`, takes `populate_attrs`'s binary
    # arm and its retention threshold as the Explicit VR twin does; left
    # under `US or OW` it would reach the generic arm, which has no
    # threshold, and what is retained would depend on the transfer syntax.
    #
    # `[ds]` is the whole ancestor chain that matters. For pydicom's
    # `AttributeError` that is an inference: it raised, so neither the
    # item nor any ancestor that propagated a `_pixel_rep` into it
    # declares Pixel Representation. Its `TypeError` (#703) says nothing
    # about Pixel Representation, and needs nothing said: it is taken
    # for unresolved only for LUT Data and the `OB or OW` waveform tags
    # (#972), whose arms read the descriptor or Waveform Bits Allocated
    # off the element's own item and never the representation.
    # The inference holds only because every item carries the
    # `_pixel_rep` its ancestors imply: pydicom stamps it when it reads an
    # `SQ`, and `populate_attrs` stamps the items `_sequence_from_un_bytes`
    # re-parses, which nothing else does.
    #
    # The rows and losses the resolver collects are discarded: the export
    # resolves again with the true ancestor chain and writes the row for
    # both twins, word for word.
    _resolve_one_ambiguous_vr(elem, ds, [ds], [], [], little_endian)
    return elem


def _pn_text(value) -> str:
    """A Person Name element's value as the file's own text.

    Args:
        value: What pydicom read for a PN element: a `PersonName`, or a
            `MultiValue` of them when the element holds several values.

    Returns:
        str: One value's text, or several joined by the backslash that
        delimited them in the file (PS3.5 6.4).
    """
    # `str()` of a `MultiValue` is the text of a Python list, so a name
    # written `A^B\C^D` was held, and exported as one value, `[A^B, C^D]`
    # (#937). The joined text is one `str`, which is what
    # `Patient.patient_name`, its store column and the identity token
    # hold, and pydicom splits it on the backslash at export, so the file
    # carries the source's values with the source's VM -- two Operators'
    # Names (VM 1-n) stay two, and a Patient's Name the source wrote with
    # two (VM 1, non-conformant) is written as the source wrote it, as a
    # multi-valued LO is. A *private* PN of several values is written
    # `PN` too, under an Explicit VR export: `_value_fits_vr` reads a
    # backslash under a recorded `PN` as the delimiter this function
    # joined with (#951; until then it was written `UT` with the re-VR
    # WARNING row, owner ruling Q6 A's residual).
    #
    # Person Names here; the four text fields of the `series` row are
    # joined the same way by `_source_text` (#985). A linkage key holding
    # several values is never joined: `_refuse_a_multi_valued_key` refuses
    # the file (#747), and a file refused for its Patient ID never has its
    # name held.
    if isinstance(value, MultiValue):
        return "\\".join(str(v) for v in value)
    return str(value)


def _source_text(value):
    """`value`, or the file's own text when the element holds several values.

    For the four text elements `ingest_worker` hands the parent as fields
    of `Series` and `Equipment`: Modality, Manufacturer, Manufacturer's
    Model Name and Device Serial Number. And, since #998, for the SOP
    Class UID it hands on as `Instance.sop_class_uid`.

    Args:
        value: What pydicom read for the element, or the caller's default
            for an absent one.

    Returns:
        The values joined by the backslash that delimited them in the file
        (PS3.5 6.4) when pydicom read a `MultiValue`; `value` itself, of
        whatever type, otherwise.
    """
    # A `MultiValue` is not a value sqlite binds. Handed on as pydicom gave
    # it, one such file made the `save(sync=True)` that ends `ingest()`
    # raise `sqlite3.ProgrammingError: Error binding parameter N: type
    # 'MultiValue' is not supported`, and nothing from the folder was
    # stored, an unchanged file beside it included (#985). Joined, not
    # refused (owner ruling Q5 A): nothing is linked by these four, which
    # is what sets them apart from #747's keys, and no file is written
    # from them (#869) -- the instance's own element is held by
    # `populate_attrs` and exported with the source's values. A machine
    # rule compares the joined text, so it matches a rule written with
    # the same text and no other.
    #
    # Only a `MultiValue` is touched. One value, an empty element and an
    # absent one are handed on exactly as before: this is not `str()`.
    if isinstance(value, MultiValue):
        return "\\".join(str(v) for v in value)
    return value


def _process_safe(value):
    """`value`, or its items as a `list` when it cannot be pickled.

    Only a `MultiValue` that fails to pickle is converted; every other
    value, including a picklable `MultiValue`, is returned as it is. A
    `list` is what the store hands back on reload, so a converted value
    reads the same fresh and reloaded.

    Args:
        value: An element value as pydicom returned it.

    Returns:
        The value itself, or a `list` of its items.
    """
    # pydicom 3.0.2 holds a LUT Descriptor -- Red, Green or Blue Palette
    # Color (0028,1101-1103) or LUT Descriptor (0028,3002) -- read under
    # Implicit VR (what `export(use_compression=False)` wrote until #1107,
    # and what other tools still write) as a
    # `MultiValue` whose item constructor is `_skip_conversion`, a closure
    # local to `DataElement._convert_value`. Stored as it is, it makes the
    # `Instance` unpicklable, and `ingest_worker`'s result is pickled by
    # the pool *outside* the worker's `try`, so one such file would raise
    # out of `ingest()` and lose the whole pass.
    #
    # Only what cannot be pickled: a fresh ingest keeps the `MultiValue`
    # pydicom handed back, and that in-memory shape is relied on.
    # Picklability, not the constructor's name or pydicom's
    # `_LUT_DESCRIPTOR_TAGS` (both pydicom internals), is the property the
    # worker boundary needs, and it catches the next local constructor
    # pydicom adds.
    if not isinstance(value, MultiValue):
        return value
    try:
        pickle.dumps(value)
    except Exception:  # pylint: disable=broad-exception-caught
        return list(value)
    return value


def _record_private_vr(item, tag: str, elem, implicit: bool = False) -> None:
    """Record the VR of a private element beside its value on `item`.

    Recorded for an odd-group element only, and only a VR the file
    stated: never `UN`, which is what `populate_attrs` holds a private
    data element under when the file stated no VR for it (Implicit VR, or
    Explicit VR `UN`; #740), whatever pydicom's private dictionary names
    for its creator. A bytes value's VR is recorded when the file stated
    it, and so is the private creator's `LO`. Behind that, never for a
    binary-VR element read from an Implicit VR dataset.

    Args:
        item (DicomItem): The item the element was read into.
        tag (str): The element's `"gggg,eeee"` tag.
        elem: The pydicom `DataElement`.
        implicit (bool): Whether the dataset holding the element was read
            as Implicit VR (the caller's reading of `original_encoding`).
            Defaults to False.
    """
    # Odd group only: an even-group tag resolves its VR from the standard
    # dictionary at export time, and a recorded one would be a second
    # answer that can drift from it.
    if elem.tag.group % 2 != 1:
        return
    # `UN` is the absence of an answer, not an answer. It is what pydicom
    # hands back for a private element under Implicit VR when its private
    # dictionary does not know the creator; nothing is recorded for it.
    if elem.VR == 'UN':
        return
    # Under Implicit VR the file stated no VR, and for a creator pydicom's
    # private dictionary knows, what it hands back is that dictionary's
    # guess, relabelled from `UN` by `replace_un_with_known_vr`
    # (`SIEMENS CSA HEADER` (0029,xx10) reads `OB`, `TOSHIBA_MEC_MR3`
    # (700D,xx90) `OF`). Recorded, the guess would be written as though
    # the file had said it, and a six-byte `OF` would draw a re-VR
    # `WARNING` over a VR the file never declared. So a binary-VR element
    # from such a dataset records nothing and is written `UN`.
    #
    # Since #740 this gate is the second line, not the first:
    # `populate_attrs` holds every private data element whose VR the file
    # did not state as `UN` before pydicom relabels it, text and numbers
    # included, so such an element stops at the `UN` test above. This one
    # still speaks for an element something converted before
    # `populate_attrs` asked (`_vr_unstated_private`'s first clause).
    #
    # A bytes value from an explicit-VR file is recorded: a kept private
    # element is written faithfully. Its VR lives in `attributes_json`
    # beside the value (the root `__vrs__` for a top-level tag, the item's
    # own below it), because `_split_core_and_private` routes an odd-group
    # `bytes` value there rather than to `instance_attributes`, and
    # `_value_fits_vr` writes it when the bytes are whole words of it.
    #
    # The private creator (gggg,0010) is recorded too: its `LO` is what the
    # fallback guesses anyway, and leaving it out would make the one tag
    # every private block depends on the one tag with no recorded VR.
    #
    # By the VR, not the value's type: a zero-length element's value is
    # None, and is retained as `b""` all the same.
    if implicit and elem.VR in _BINARY_VR_WORD:
        return
    item.record_attr_vr(tag, str(elem.VR))


def process_sequence(tag, elem, parent_item, dropped: list = None,
                     unscanned: list = None, nested: list = None,
                     path: tuple = (), unconverted: list = None,
                     waveform_bits=None, ambiguous: list = None):
    """Recursively parse a Sequence (SQ) element into `parent_item`.

    Adds the sequence to `parent_item` even when it has zero items (so an
    empty sequence is carried and exported as a zero-item `SQ`), then
    populates one `DicomItem` per item with `populate_attrs`, as a
    non-root item at every depth. The collector lists are forwarded to
    every item and appended to as `populate_attrs` describes.

    Args:
        tag (str): The sequence's `"gggg,eeee"` tag.
        elem (DataElement): The pydicom SQ element, or a `Sequence`
            recovered from `UN` bytes.
        parent_item (DicomItem): The item the sequence belongs to.
        dropped (list, optional): `populate_attrs`'s loss collector.
        unscanned (list, optional): `populate_attrs`'s unscanned-value
            collector.
        nested (list, optional): `populate_attrs`'s nested Pixel Data
            collector.
        path (tuple): The `(sequence_tag, index)` route to `parent_item`;
            each item extends it by its own step, as `iter_item_tree` does.
        unconverted (list, optional): `populate_attrs`'s byte-order
            collector.
        waveform_bits (int, optional): Waveform Bits Allocated of the
            nearest enclosing Waveform Sequence item, or None.
        ambiguous (list, optional): `populate_attrs`'s #700 collector.
    """
    # Unconditional rather than guarded by `if not len(elem)`: the item
    # loop makes zero calls for "present, no items", and without this the
    # sequence would be absent from the export with no loss reported.
    parent_item.add_sequence(tag)
    # This loop is the one place the path grows. `index` is a position,
    # and a position is the only identity a sequence item has, so a blob
    # keyed on one is only as good as the graph holding still between
    # ingest and export; the export re-checks geometry before it writes
    # (`_write_back_nested_pixels`). A sequence recovered from `UN` bytes
    # gets a path too, or its carried bytes could not find their home.
    for index, ds_item in enumerate(elem):
        seq_item = DicomItem()
        populate_attrs(ds_item, seq_item, dropped, is_root=False,
                       unscanned=unscanned, nested=nested,
                       path=path + ((tag, index),),
                       unconverted=unconverted, waveform_bits=waveform_bits,
                       ambiguous=ambiguous)
        parent_item.add_sequence_item(tag, seq_item)


#: The one transfer syntax under which a colour image with no Planar
#: Configuration is still refused (#1134, owner ruling of 2026-10-16).
#: Compared as a string.
_PLANAR_NOT_INFERRED_UNDER = "1.2.840.10008.1.2.5"  # RLE Lossless

#: The transfer syntaxes whose compressed stream fixes how colour components
#: are laid out, so a declared Planar Configuration (0028,0006) is read as 0
#: whatever its value (#1137, owner rulings R20 and R20a of 2026-10-16;
#: PS3.5 §8.2.1, §8.2.3, §8.2.4, §8.2.14). Every compressed syntax this
#: library decodes but RLE Lossless, whose decoder ignores the element and
#: which the ruling excludes: `_CARRIABLE_TRANSFER_SYNTAXES` less the native
#: syntaxes, Deflated and RLE, which a test pins, so a syntax added there is
#: red until someone decides which side of this it is on. Equal today to
#: `_IMAGECODECS_FALLBACK_SYNTAXES` too, which is a different question
#: (which decoders exist) and deliberately not the one pinned. UID strings,
#: for the reason `_CARRIABLE_TRANSFER_SYNTAXES` gives.
_PLANAR_FIXED_BY_STREAM = frozenset({
    "1.2.840.10008.1.2.4.50",   # JPEG Baseline
    "1.2.840.10008.1.2.4.51",   # JPEG Extended
    "1.2.840.10008.1.2.4.57",   # JPEG Lossless, Non-Hierarchical
    "1.2.840.10008.1.2.4.70",   # JPEG Lossless, SV1
    "1.2.840.10008.1.2.4.80",   # JPEG-LS Lossless
    "1.2.840.10008.1.2.4.81",   # JPEG-LS Near-Lossless
    "1.2.840.10008.1.2.4.90",   # JPEG 2000 (Lossless Only)
    "1.2.840.10008.1.2.4.91",   # JPEG 2000
    "1.2.840.10008.1.2.4.201",  # HTJ2K Lossless
    "1.2.840.10008.1.2.4.202",  # HTJ2K Lossless RPCL
    "1.2.840.10008.1.2.4.203",  # HTJ2K
})


def _planar_configuration_to_infer(ds) -> Optional[str]:
    """`"absent"` or `"empty"` when (0028,0006) is to be read as 0, else None (#1134).

    Planar Configuration is Type 1C, required when Samples per Pixel is
    above 1, and pydicom refuses a header without it before any decoder
    runs. By the owner's ruling of 2026-10-16 such an image is read
    color-by-pixel (0) under every transfer syntax but RLE Lossless, with
    no check of the pixels and no setting. That is: the dataset holds
    `PixelData` (Float and Double Float Pixel Data are not decoded
    here, #226), more than one sample per pixel, and (0028,0006) either missing
    (`"absent"`) or present with no value (`"empty"`).

    Read only; `_decode_pixels` writes the element.

    Args:
        ds: The pydicom `Dataset`, or a sequence item with a borrowed
            `file_meta`.

    Returns:
        Optional[str]: `"absent"`, `"empty"`, or None for any other
        dataset, including one any of these reads fail on: pydicom then
        refuses it in its own words.
    """
    try:
        # RLE's decoder fixes its own layout (planar, segment by segment)
        # and ignores the element, so no value is "the" inference there;
        # the exclusion is the ruling, not a decoding necessity.
        if str(ds.file_meta.TransferSyntaxUID) == _PLANAR_NOT_INFERRED_UNDER:
            return None
        if "PixelData" not in ds or int(ds.SamplesPerPixel) <= 1:
            return None
        # Raw, with `keep_deferred`: without it pydicom converts a
        # zero-length element on the spot, and its value is then None
        # like a deferred element's, so `.value is None` cannot tell
        # them apart (#740). Zero length is `length == 0`.
        elem = ds.get_item(0x00280006, keep_deferred=True)
    except Exception:  # pylint: disable=broad-except
        return None
    if elem is None:
        return "absent"
    if getattr(elem, "is_raw", False) or not hasattr(elem, "VM"):
        return "empty" if elem.length == 0 else None
    return "empty" if elem.VM == 0 else None


def _planar_configuration_to_override(ds) -> Optional[str]:
    """`"declared"` when a declared (0028,0006) is to be read as 0, else None (#1137).

    Under the syntaxes of `_PLANAR_FIXED_BY_STREAM` the stream fixes the
    layout and PS3.5 calls the element irrelevant there, but pydicom's
    Pillow plugin (JPEG Baseline and Extended, 8-bit JPEG 2000) returns
    interleaved samples and pydicom then lays them out by the element, so
    a declared 1 split one interleaved image into three planes; and a 2
    was refused, although the stream decodes exactly. By the owner's
    rulings R20 and R20a every declared value but 0 (1, 2 or more, a
    multi-valued element) is read as 0 there: the dataset holds
    `PixelData`, more than one sample per pixel, and an element with a
    value. Absent and empty are #1134's (`_planar_configuration_to_infer`),
    so the two never answer for one dataset.

    Read only; `_decode_pixels` writes the element.

    Args:
        ds: The pydicom `Dataset`, or a sequence item with a borrowed
            `file_meta`.

    Returns:
        Optional[str]: `"declared"`, or None for any other dataset,
        including one any of these reads fail on: pydicom then refuses it
        in its own words.
    """
    try:
        if str(ds.file_meta.TransferSyntaxUID) not in _PLANAR_FIXED_BY_STREAM:
            return None
        if "PixelData" not in ds or int(ds.SamplesPerPixel) <= 1:
            return None
        # Disjoint from #1134 by construction: absent and empty are its.
        if _planar_configuration_to_infer(ds) is not None or 0x00280006 not in ds:
            return None
        value = ds[0x00280006].value
    except Exception:  # pylint: disable=broad-except
        return None
    # `type(...) is int`, not `isinstance`: a `MultiValue` is not the value
    # 0, and neither is a `bool`.
    if type(value) is int and value == 0:  # pylint: disable=unidiomatic-typecheck
        return None
    return "declared"


def _planar_configuration_override_note() -> str:
    """The INFO note an export makes for an overridden Planar Configuration.

    Names no file, no header value and no number (#1137), so it holds for
    a declared 1, a 2 or a list alike.

    Returns:
        str: The note.
    """
    return ("Planar Configuration (0028,0006) declared a value other than 0 "
            "in the source file, under a compressed transfer syntax whose "
            "stream fixes how colour components are laid out (PS3.5 8.2); "
            "read as 0, color-by-pixel, at ingest, and written as 0.")


def _planar_configuration_note(how: str) -> str:
    """The INFO note an export makes for an inferred Planar Configuration.

    Names no file, no header value and no number (#1134).

    Args:
        how (str): `"absent"` or `"empty"`, as
            `_planar_configuration_to_infer` answered at ingest.

    Returns:
        str: The note.
    """
    held = "was absent" if how == "absent" else "held no value"
    return (f"Planar Configuration (0028,0006) {held} in the source file, "
            f"where an image of more than one sample per pixel requires it "
            f"(PS3.3 C.7.6.3.1.3); read as 0, color-by-pixel, at ingest, "
            f"and written as 0. Nothing in the file confirmed that layout.")


class _PydicomNotAsked(RuntimeError):
    """Stands where pydicom's failure would, for a file it was not given (#1267).

    Never leaves `_decode_pixels`: the fallback's refusal is raised from it
    as a plain `RuntimeError`.
    """


def _decode_pixels(ds, *, allow_excess_frames=None, as_rgb=None,
                   number_of_frames=None,
                   beyond=None) -> Tuple[np.ndarray, str]:
    """The array `Dataset.pixel_array` returns, and the colour space it is in.

    Every door that decodes a file's pixels calls this -- ingest at the top
    level and for nested items, `Instance.get_pixel_data()` from a file,
    and the export readback -- so a file is refused in the same words, or
    read to the same array under the same label, whichever door reads it.

    The colour space is pydicom's decode metadata, not the declared
    `PhotometricInterpretation`: with pydicom's default `as_rgb=True` every
    8-bit YBR family comes back RGB, and the dataset's own label is left as
    it was. A caller that stores the array has to store this answer with
    it.

    One side effect on `ds`: a colour image with no Planar Configuration,
    or an empty one, under any syntax but RLE Lossless
    (`_planar_configuration_to_infer`), is given `PlanarConfiguration` 0
    on the dataset passed in, before any check of the header (#1134); and
    so is a colour image declaring a value other than 0 under a syntax
    whose stream fixes the layout (`_planar_configuration_to_override`, #1137).
    The file it was read from is not modified. A caller that
    records the inference or the override asks the predicate before
    calling this.

    pydicom is asked first. Where a frame is lossless JPEG with a point
    transform (`imagecodecs_handler.has_a_point_transform`), or DCT with no
    EOI marker (`has_a_dct_frame_without_eoi`), only its Pillow plugin is
    asked. Pillow reads neither JPEG Lossless nor JPEG-LS: a lossless JPEG
    file with a point transform, and a JPEG-LS file with a frame that has no
    EOI marker (`has_a_jpeg_ls_frame_without_eoi`), go straight to
    `imagecodecs`. For `_IMAGECODECS_FALLBACK_SYNTAXES` only, a
    `RuntimeError` or `ValueError` from pydicom falls through to
    `imagecodecs` (`_decode_with_imagecodecs`, which refuses a decode that
    disagrees with the header), after the header has been validated in
    pydicom's own words (`_validate_like_pydicom`). A file the fallback
    reads writes no row. Every frame is returned by default, including
    frames an encapsulated offset table names beyond NumberOfFrames.

    Args:
        ds: The pydicom `Dataset` (or a sequence item with a borrowed
            `file_meta`) to decode.
        allow_excess_frames (bool, optional): `False` keeps only the
            declared frames. Forwarded only when given. Passed by
            `ingest_worker` and `_decode_nested_pixels` when
            `offset_table_frame_count` has reported an excess, which they
            report.
        as_rgb (bool, optional): `False` asks for the stored samples
            rather than pydicom's colour conversion. Forwarded only when
            given; only the export readback passes it. The imagecodecs
            fallback does not take it.
        number_of_frames (int, optional): How many frames an RLE buffer's
            fragments hold, from `offset_table_frame_count`'s RLE count.
            With `allow_excess_frames=False`, the excess is then dropped
            here, keeping `declared_frame_count(ds)` frames; a single kept
            frame has no leading axis.
        beyond (dict, optional): Filled by the imagecodecs fallback's
            JPEG Lossless decode when a sample above the stream's own
            precision is read from its low bits under PixelRepresentation
            1 (#682); see `imagecodecs_handler._masked_beyond_precision`.
            Only `ingest_worker` passes it. Never filled on pydicom's route.

    Returns:
        Tuple[np.ndarray, str]: The contiguous, native-byte-order array in
        `pixel_array`'s shape -- `(rows, cols[, samples])` for one frame,
        `(frames, ...)` for more -- and the Photometric Interpretation it
        is in.

    Raises:
        AttributeError: A dataset with no `file_meta` transfer syntax (a
            `force=True` read), or a header pydicom's validation refuses
            for a missing element.
        RuntimeError: A signed JPEG 2000 codestream under
            PixelRepresentation 0 (refused before pydicom is asked);
            encapsulated fragments with no frame boundary; or any decode
            neither pydicom nor the fallback accepts, where pydicom's own
            failure was a `RuntimeError`.
        ValueError: A header pydicom's validation refuses; a pydicom
            `ValueError` for a syntax with no fallback; or one the
            fallback could not read either, which keeps pydicom's class
            (#683).
    """
    # Read as an attribute, outside the `try`, never with a default: a
    # `force=True` read with no file meta must raise `AttributeError` into
    # the caller's `Decompression Failed` row, not reach the fallback. A
    # default would decode it under Explicit VR LE -- garbage geometry and
    # no row at all.
    ts = ds.file_meta.TransferSyntaxUID
    # Before pydicom, the refusals on what the file holds
    # (`refusal_before_decode`): a signed JPEG 2000 codestream under
    # PixelRepresentation 0, which Pillow decodes at monochrome depths and
    # 8-bit colour with the samples shifted by 2^(bits-1) and no error; a
    # lossless JPEG frame cut short, whose missing part a decoder makes up
    # with no error (#1271); a native 1-bit frame that is not a whole number of bytes under more
    # bytes than its declared frames, which pydicom slices by a `float`
    # and fails on in CPython's words for a slice (#669); and an Extended
    # Offset Table pydicom walks by that is no whole number of 8-byte
    # offsets, which pydicom unpacks and fails on in `struct`'s words
    # (#621; `offset_table_frame_count` offers no count for it, so every
    # door arrives here). Here rather than at each door, so ingest, the
    # Instance door, the readback and an icon refuse each in one sentence.
    #
    # A colour image with no Planar Configuration is read as 0 (#1134),
    # by supplying the element on this in-memory dataset; the source file
    # is never touched. After the `ts` read, so a `force=True` read with
    # no file meta still raises first; before `refusal_before_decode` and
    # the fallback's `_validate_like_pydicom`, because each builds its own
    # pydicom runner and would otherwise see a header pydicom refuses.
    # Not an `as_array(planar_configuration=0)` option for the same
    # reason: only `as_array` takes options, so a native 1-bit colour
    # file with excess bytes would lose #669's sentence to CPython's
    # `slice indices must be integers`.
    #
    # And a declared value other than 0 under a syntax whose stream fixes
    # the layout (#1137), at the same place for the same reasons: pydicom's
    # runner reads the element from the dataset whatever plugin decodes,
    # and Pillow's plugin does not reset it, so this is right for every
    # plugin a user may have installed as well as for the ones shipped.
    if (_planar_configuration_to_infer(ds) is not None
            or _planar_configuration_to_override(ds) is not None):
        ds.PlanarConfiguration = 0
    # A decode that drops the excess skips the 1-bit refusal (#1094):
    # pydicom with `allow_excess_frames=False` reads the declared frames.
    refusal = refusal_before_decode(
        ds, keeps_every_frame=allow_excess_frames is not False)
    if refusal is not None:
        raise RuntimeError(refusal)
    # An Extended Offset Table with no Lengths to read it by, under a
    # header pydicom refuses for another element (#1086): pydicom's decode
    # would fail on the Lengths element first, in CPython's words, so its
    # own validation is asked without the table, and its refusal naming
    # the element is raised in its class. A no-op for every other file.
    validate_without_the_table(ds)
    # Each keyword is forwarded only when given. On pydicom 3.0.2
    # `as_array(ds, allow_excess_frames=None)` truncates exactly as `False`
    # does, so passing a None through would silently truncate every
    # decode. `as_rgb` likewise, so every ingest decode keeps pydicom's
    # default. The readback passes `as_rgb=False` because with the default
    # an 8-bit YBR file comes back RGB and fails although it is correct;
    # the fallback does not take it and need not, since the exporter
    # writes only native syntaxes (which never reach the fallback) and
    # JPEG 2000 (where it returns the encoder's samples). Its one
    # conversion, 8-bit `YBR_FULL` under JPEG-LS (`_FALLBACK_JPEGLS`), is
    # not a file the exporter can write. A new export syntax the fallback
    # converts would need `as_rgb` threaded through.
    kwargs = {}
    if allow_excess_frames is not None:
        kwargs["allow_excess_frames"] = allow_excess_frames
    if as_rgb is not None:
        kwargs["as_rgb"] = as_rgb
    # RLE streams carry no end marker, so pydicom's fragment walk joins
    # every fragment into one frame and raises a bare `StopIteration` for
    # frame 1, or under NumberOfFrames 1 keeps frame 0 and loses the rest.
    # The fragment count takes pydicom's `nr_fragments == number_of_frames`
    # branch instead, which returns every frame.
    if number_of_frames is not None:
        kwargs["number_of_frames"] = number_of_frames
    # A T.81 stream wider than BitsStored is read by its own precision on
    # pydicom's route too. pydicom masks every T.81 decode to BitsStored
    # (`correct_unused_bits`, its default for these syntaxes), where the
    # fallback, JPEG 2000 and JPEG-LS read the stream's width: an 8-bit
    # JPEG Baseline stream under BitsStored 6 would read 60 for 252. The
    # mask is also pydicom's *sign extension* for them (a left shift, then
    # an arithmetic right shift), so with it off a plugin such as
    # pylibjpeg-libjpeg returns a signed stream's unextended pattern (2048
    # for -2048) and `_extend_each_frame` puts it back. At a width equal to
    # the container's, as for Pillow's `int8`, that is a pure
    # reinterpretation.
    #
    # Every frame's precision, never frame 0's for all. The mask is one
    # switch for the whole decode, so it is off when any frame is wider;
    # the extension is per frame, so a conformant frame behind a wider
    # frame 0 is extended at BitsStored, as the fallback extends it.
    wider = _t81_frames_wider(ds, ts)
    # A lossless JPEG frame with a point transform is kept from pydicom's
    # plugins (#1267): pylibjpeg-libjpeg, which a user may have installed,
    # returns other samples for it with no error, so there would be nothing
    # to fall back from. Decided on the file alone, never on what is
    # installed, so two machines read it alike. Every other file is still
    # pydicom's first (owner ruling 2026-12-19).
    #
    # **All but Pillow's**, which pydicom has for `.50` and `.51` only. It
    # applies the point transform, and the fallback refuses a signed, palette
    # or colour file under those two, so not asking it would refuse files
    # every release has read (review of #1272). Under `.57`/`.70` there is
    # no plugin left to ask: raised inside the `try`, so the fallback's
    # checks and words are the ones that run.
    #
    # Pillow's alone too for a DCT frame with no EOI marker (#1271), which
    # that plugin fills in with no error. Not a refusal: Pillow reads one
    # that lost the marker alone, and refuses one that lost data.
    #
    # A JPEG-LS frame with no EOI marker is no plugin's (#1273): that plugin
    # fills it in too, and CharLS, behind the fallback, refuses it.
    transformed = has_a_point_transform(ds)
    not_asked = None
    if transformed and str(ts) not in _DCT_SYNTAXES:
        not_asked = PYDICOM_NOT_ASKED
    elif has_a_jpeg_ls_frame_without_eoi(ds):
        not_asked = PYDICOM_NOT_ASKED_CUT
    if str(ts) in _DCT_SYNTAXES and (transformed
                                     or has_a_dct_frame_without_eoi(ds)):
        kwargs["decoding_plugin"] = "pillow"
    if wider is not None:
        kwargs["correct_unused_bits"] = False
    try:
        # `pixel_array` calls exactly this -- `as_array` on
        # `get_decoder(ts)`, the backend `Dataset` uses unless `use_pdh` is
        # set (nothing here sets it) -- and discards the meta (pydicom
        # 3.0.2 `pixels/utils.py:1430`, the `Dataset` branch: `[0]` of the
        # `as_array` pair; the path/file branch at `:1465` spells it
        # `arr, _ =`). The meta is the one place pydicom states the
        # returned array's colour space.
        if not_asked is not None:
            raise _PydicomNotAsked(not_asked)
        arr, meta = get_decoder(ts).as_array(ds, **kwargs)
        photometric = meta["photometric_interpretation"]
    except StopIteration as exc:
        # Encapsulated fragments with no frame boundary at all: pydicom's
        # walk found no end marker, joined every fragment into one frame,
        # and `_as_array_encapsulated` got this calling `next()` for frame
        # 1 -- which `describe_exception` renders as the bare word
        # `StopIteration`, naming nothing. RLE is counted by its fragments
        # before it can reach here (`imagecodecs_handler._rle_fragment_frames`);
        # what is left is a syntax whose fragments carry no recognisable
        # marker, where the count is not knowable, so it is a refusal
        # naming both numbers. Narrow, and re-raised: an `except
        # StopIteration` that returned anything would be a silent failure.
        # Raised inside this clause, so the sibling clause below cannot
        # catch it.
        raise RuntimeError(_no_frame_boundary_words(ds)) from exc
    except (RuntimeError, ValueError) as exc:
        # pydicom first, but for the two shapes above, so a file pydicom
        # decodes keeps pydicom's bytes and label. `RuntimeError` covers
        # "all plugins are missing dependencies" and "raised by all
        # available plugins", and `_PydicomNotAsked` is one. `ValueError`
        # too: pydicom's runner reads a plugin's output buffer with the
        # *header's* dtype rather than widening the stream's container as
        # `imagecodecs_handler._in_declared_container` does, so with
        # pylibjpeg-libjpeg a conformant precision-8 JPEG Lossless stream
        # under BitsAllocated 16 raises numpy's "could not broadcast"
        # `ValueError` out of `DecodeRunner`. Without the fallback such a
        # file would ingest on a machine without the plugin and be refused
        # on one with it. `AttributeError` is deliberately not caught: the
        # no-file-meta case is read outside the `try`, and a validation
        # `AttributeError` is already pydicom's own words through
        # `_validate_like_pydicom`.
        #
        # No row when the fallback reads the file: the row would report
        # which decoder the *reader* installed, which is not a property of
        # the file, and would put two machines on opposite grades for
        # identical bytes. A stream the fallback cannot read either is
        # still refused, with pydicom's reason first.
        if str(ts) not in _IMAGECODECS_FALLBACK_SYNTAXES:
            raise
        # pydicom validates the header only once it has found a plugin, so
        # for JPEG Lossless and JPEG-LS (no plugin here) a file missing
        # BitsStored or PixelRepresentation, or declaring BitsStored 17
        # under BitsAllocated 16, would reach the fallback unvalidated.
        # (A missing or empty PlanarConfiguration no longer reaches here
        # missing: it was supplied as 0 at the top of this function,
        # #1134, and RLE, the one syntax it is not supplied under, is not
        # a fallback syntax.) Before the fallback and outside it, so the
        # refusal is pydicom's own `AttributeError` or `ValueError`, not
        # wrapped as a reason imagecodecs could not decode, and before the
        # photometric allow-list, so a header that fails both is refused in
        # pydicom's words, which name the element.
        #
        # Where a plugin existed and raised (Pillow on 16-bit colour JPEG
        # 2000) the check runs twice and passes twice, and pydicom's
        # "number of bytes of compressed pixel data matches the expected
        # number for uncompressed data" warning can be emitted twice. Do not
        # pass `validate=False` to `as_array` instead: its
        # `_validate_options` deletes a mismatched Extended Offset Table
        # from the runner it decodes with, which a separate runner cannot
        # do, so it would change what pydicom decodes.
        _validate_like_pydicom(ds, ts)
        arr, photometric = _decode_with_imagecodecs(ds, allow_excess_frames,
                                                    exc, beyond)
    else:
        # The excess of a count read one per fragment (an RLE buffer,
        # whole codestreams), dropped here because `allow_excess_frames`
        # cannot drop it: the count it truncates against is the
        # `number_of_frames` just overridden. Read through
        # `declared_frame_count`, the same reading the row names, so the
        # frames kept and the frames reported cannot drift apart. On
        # pydicom's route only: the fallback decodes the declared frames
        # and no more, and `arr[0]` of its one frame is its first row
        # (#1088). Before the extension, which reads one precision per
        # declared frame.
        if number_of_frames is not None and allow_excess_frames is False:
            kept = declared_frame_count(ds)
            arr = arr[0] if kept == 1 else arr[:kept]
        # pydicom's decode only, outside the `try`: the fallback extends
        # its own (`_decode_frame`), and a refusal here is not a reason to
        # ask it.
        if wider is not None:
            arr = _extend_each_frame(arr, ds, wider)
    # Native byte order, at the one exit every door leaves by. pydicom
    # returns a big-endian source in the file's own order (`>u2`, `>i2`,
    # `>u4`) with the right *values*, and every caller that stores the
    # array stores `tobytes()`, which the sidecar loader reads as native
    # (`[0, 100, 4000, 4095]` would come back `[0, 25600, 40975, 65295]`).
    # `Instance.set_pixel_data` normalises a caller's array the same way.
    # The export readback cannot see this class of defect: it compares the
    # written file with the array written, not with the source.
    if arr.dtype.byteorder not in ('=', '|'):
        arr = arr.astype(arr.dtype.newbyteorder('='))
    return np.ascontiguousarray(arr), photometric


def _no_frame_boundary_words(ds) -> str:
    """The refusal for encapsulated fragments the decode could not split into the declared frames.

    Names the fragment count, read the way pydicom's generator reads it
    (or says it could not be counted), the table pydicom read by where
    there is one, and the declared NumberOfFrames.

    Args:
        ds: The pydicom `Dataset` whose Pixel Data could not be split.

    Returns:
        str: One sentence for the `RuntimeError` `_decode_pixels` raises.
    """
    # `Instance.get_pixel_data`'s file arm raises these words as they
    # stand, and routes on none of them: "no pixels" is decided by asking
    # the dataset since #1093 (not by "no pixel data" in a message), and
    # its codecs-missing message from state since #623 (not by
    # "decompress" or "missing dependencies").
    #
    # **The clause is built from what the file holds** (#1067), in the
    # order pydicom reads by: an Extended Offset Table it walks by
    # (`extended_offsets`), then a populated Basic Offset Table, each
    # named with the frames it names. Such a table *runs out*, which is
    # not a missing boundary, so "pydicom found no frame boundary" is said
    # only where no table is walked. No door reaches a walked table here:
    # ingest, the read door and an icon refuse on the count first
    # (`imagecodecs_handler.offset_table_frame_count`), which since #1067
    # counts a dropped Extended Offset Table naming more by the populated
    # Basic Offset Table naming fewer. A direct call of the decode does.
    #
    # **"pydicom walks by" is said only of a table it does not walk by**:
    # an Extended Offset Table pydicom drops (its Lengths element is
    # another length) over an empty Basic Offset Table. Without it the
    # clause would say "no offset table" of a dataset holding one.
    #
    # The `except` branch says nothing about the table, because it has
    # parsed nothing to say it from.
    declared = declared_frame_count(ds)
    try:
        buf = BytesIO(ds.PixelData)
        basic = parse_basic_offsets(buf)
        fragments, _offsets = parse_fragments(buf)
    except Exception:  # pylint: disable=broad-except
        return (f"Pixel Data holds fragments pydicom could not count, and "
                f"NumberOfFrames declares {declared}: pydicom found no frame "
                f"boundary in them, so the declared frames cannot be read")
    held = f"holds {fragments} fragment{'' if fragments == 1 else 's'}"
    walked = extended_offsets(ds)
    if walked is not None:
        named = len(walked[0]) // 8
        table = "an Extended Offset Table"
    elif basic:
        named = len(basic)
        table = "a Basic Offset Table"
    else:
        table = ("no offset table pydicom walks by"
                 if ds.get("ExtendedOffsetTable") else "no offset table")
        return (f"Pixel Data {held} with {table}, and NumberOfFrames "
                f"declares {declared}: pydicom found no frame boundary in "
                f"them, so the declared frames cannot be read")
    return (f"Pixel Data {held} with {table} naming {named} "
            f"frame{'' if named == 1 else 's'}, and NumberOfFrames declares "
            f"{declared}: the declared frames cannot be read")


def _t81_frames_wider(ds, ts) -> Optional[list]:
    """Every declared frame's `(stream, precision)`, when any is wider than BitsStored.

    Args:
        ds: The pydicom `Dataset` about to be decoded.
        ts: Its transfer syntax UID.

    Returns:
        Optional[list]: `frame_precisions(ds)`, or None for any syntax but
        T.81 (`.50/.51/.57/.70`), for a BitsStored that is absent or not an
        integer (pydicom's validation refuses it in its own words), and
        when no frame's stream is wider -- the conformant case, which
        pydicom masks and extends itself.
    """
    if str(ts) not in T81_SYNTAXES:
        return None
    try:
        bits_stored = int(ds.BitsStored)
    except (AttributeError, TypeError, ValueError):
        return None
    precisions = frame_precisions(ds)
    if any(precision is not None and precision > bits_stored
           for _stream, precision in precisions):
        return precisions
    return None


def _extend_each_frame(arr, ds, precisions):
    """pydicom's unmasked T.81 decode, each frame sign-extended as the fallback extends it.

    Frame `i` is extended from its own stream's precision where that is
    wider than BitsStored, and from BitsStored otherwise; a frame past
    `precisions` is extended from BitsStored. Unsigned frames are returned
    untouched.

    Args:
        arr (np.ndarray): pydicom's decode with `correct_unused_bits` off.
        ds: The decoded `Dataset`, for BitsStored and SamplesPerPixel.
        precisions (list): `_t81_frames_wider`'s `(stream, precision)` per
            declared frame.

    Returns:
        np.ndarray: The extended array, in `arr`'s shape.
    """
    # Exactly `imagecodecs_handler._decode_frame`'s JPEG Lossless arm, so
    # both routes give one answer frame by frame. The frame axis comes from
    # the array's rank against SamplesPerPixel, not from NumberOfFrames:
    # pydicom returns one frame without it.
    bits_stored = int(ds.BitsStored)
    samples = int(getattr(ds, "SamplesPerPixel", 1) or 1)
    single = arr.ndim == (2 if samples == 1 else 3)
    frames = arr[np.newaxis] if single else arr
    extended = []
    for index, frame in enumerate(frames):
        precision = (precisions[index][1] if index < len(precisions)
                     else None)
        extended.append(_sign_extend(
            frame, ds, precision if precision is not None
            and precision > bits_stored else None))
    return extended[0] if single else np.stack(extended)


def _validate_like_pydicom(ds, ts) -> None:
    """Run pydicom's header validation, where pydicom never got to run it.

    `DecodeRunner.validate()` is the call `Decoder.as_array` makes after
    it has found a plugin (pydicom 3.0.0 through 3.0.2), so this raises
    exactly what `as_array` would.

    Args:
        ds: The `Dataset` (or sequence item) whose group 0028 is checked.
        ts: The transfer syntax UID to validate under. Passed rather than
            read, because `_decode_nested_pixels` hands in an item whose
            `file_meta` it borrowed and `set_source` reads only the item's
            own group 0028.

    Raises:
        AttributeError: A required element is missing, e.g.
            `Missing required element: (0028,0101) 'Bits Stored'`.
        ValueError: An element's value is invalid, e.g. `A (0028,0101)
            'Bits Stored' value of '17' is invalid ...` or `Unknown
            (0028,0004) 'Photometric Interpretation' value 'NONSENSE'`.
    """
    runner = DecodeRunner(ts)
    runner.set_source(ds)
    runner.validate()


def _decode_with_imagecodecs(ds, allow_excess_frames,
                             pydicom_error, beyond=None) -> Tuple[np.ndarray, str]:
    """`_decode_pixels`' fallback: decode with imagecodecs, then refuse what does not fit.

    The decode is accepted only when it matches the header, and refused
    when the declared colour space is not one `_FALLBACK_PHOTOMETRICS`
    labels under this syntax (or would need a conversion of samples wider
    than 8 bits); when the offset table names fewer frames than declared,
    or more and the caller did not pass `allow_excess_frames=False`; or
    when the output's itemsize, signedness, size or shape disagrees with
    BitsAllocated, PixelRepresentation, Rows x Columns x SamplesPerPixel x
    frames.

    Args:
        ds: The pydicom `Dataset` pydicom could not decode.
        allow_excess_frames: `False` decodes an offset-table excess to the
            declared frames; anything else refuses it.
        pydicom_error (Exception): pydicom's failure, which every refusal
            names first and chains from.
        beyond (dict, optional): Handed to `decode_declared_frames` (#682).

    Returns:
        Tuple[np.ndarray, str]: The array in the shape `pixel_array`
        returns -- `(rows, cols[, samples])` for one frame, `(frames, ...)`
        for more -- and the Photometric Interpretation it is in, from
        `_FALLBACK_PHOTOMETRICS`: the declared one, or `RGB` where the
        decode converted it.

    Raises:
        RuntimeError: `<pydicom's words>; imagecodecs could not decode it
            either: <why>`, for every refusal above and any decoder error
            (no "either" where pydicom was not asked, #1267),
            where pydicom's failure was a `RuntimeError`.
        ValueError: The same words, where pydicom's failure was a
            `ValueError` (#683).
    """
    # pydicom's reason stays first so the ingest row still reads
    # `Decompression Failed: <pydicom's words>`.
    def refused(why):
        """The refusal, pydicom's reason first and in pydicom's class.

        Args:
            why (str): Why imagecodecs' decode is refused.

        Returns:
            Exception: The exception to raise: exactly `ValueError` where
            pydicom's failure is one, exactly `RuntimeError` otherwise.
        """
        # The row a user reads begins with this class, and the words
        # after it are pydicom's: `Decompression Failed: RuntimeError:
        # could not broadcast ...` named a class pydicom never raised
        # (#683). One of two exact classes, never `type(pydicom_error)`:
        # a subclass need not take one string (`UnicodeDecodeError` takes
        # five arguments), and the sentence is not that class's own.
        # `_decode_pixels` catches `(RuntimeError, ValueError)` before it
        # calls this, so no other family arrives.
        kind = (ValueError if isinstance(pydicom_error, ValueError)
                else RuntimeError)
        either = ("" if isinstance(pydicom_error, _PydicomNotAsked)
                  else " either")
        return kind(
            f"{pydicom_error}; imagecodecs could not decode it{either}: {why}")

    ts = ds.file_meta.TransferSyntaxUID
    photometric = str(getattr(ds, "PhotometricInterpretation", "") or "")
    # imagecodecs does not say what colour space it returned, or how it
    # laid the samples out, so the stored label is what a decode under
    # this syntax has been measured to return for the declared one, and a
    # declaration with no entry is refused. This is also the only check
    # that keeps out a planar/interleaved swap, which has the right dtype,
    # size and shape.
    labels = _FALLBACK_PHOTOMETRICS.get(str(ts), {})
    if photometric not in labels:
        name = getattr(ts, "name", "")
        syntax = f"{name} ({ts})" if name and name != str(ts) else str(ts)
        raise refused(
            f"its declared colour space {photometric!r} is not one this "
            f"fallback labels under {syntax}: imagecodecs does not say "
            f"what colour space or sample layout it decoded to, so the "
            f"declared label is repeated only where a decode under that "
            f"syntax has been measured to match it") from pydicom_error
    stored_label = labels[photometric]
    convert = (stored_label != photometric
               and str(ts) not in _FALLBACK_DECODER_CONVERTS)
    bits = int(ds.BitsAllocated)
    if convert and bits != 8:
        # Every door's refusal, the Instance door included: a recorded
        # limit rather than a conversion ahead of pydicom, which refuses
        # the native form as well ("Invalid ndarray.dtype 'uint16' for
        # color space conversion"); `docs/codecs.md` says so.
        raise refused(
            f"its declared colour space {photometric!r} is {bits}-bit, and "
            f"the conversion to {stored_label} this fallback would make, "
            f"pydicom's `convert_color_space`, takes 8-bit samples only") \
            from pydicom_error
    # The conversion itself, and the refusal of a signed 8-bit frame, are
    # the handler's, so ingest and both read doors make them by one rule;
    # converting here instead would let ingest store RGB while the read
    # doors return the YBR samples. `convert` above and the handler's
    # `CONVERTS_TO` must name the same rows.
    try:
        conversion = colour_conversion(ds)
    except RuntimeError as exc:
        raise refused(str(exc)) from pydicom_error

    # Fewer frames than declared is always refused. An excess is dropped
    # only when the caller passed `allow_excess_frames=False` (the two
    # callers that do write the row); pydicom's default returns every
    # frame, and an array holding more frames than its header declares is
    # one nothing can read back.
    counted = offset_table_frame_count(ds)
    if counted is not None and counted[0] != counted[1]:
        if counted[0] < counted[1]:
            raise refused(frame_count_mismatch_words(counted)) \
                from pydicom_error
        if allow_excess_frames is not False:
            raise refused(
                f"{frame_count_mismatch_words(counted)}, and this decode "
                f"was not asked to drop the excess") from pydicom_error
    frames = (counted[1] if counted is not None
              else max(1, int(getattr(ds, "NumberOfFrames", 1) or 1)))
    # Whole codestreams under one declared frame are walked one per
    # fragment, or the generator joins them and the first stream's
    # decoder meets the second (#1088).
    held = (counted[0] if counted is not None
            and read_one_per_fragment(counted[3]) else None)

    try:
        # `beyond` is filled only here, on the fallback route: a pydicom
        # plugin decodes before this is asked, and that route's clamp is
        # what #671 accepted as route-dependent (#682).
        arr = decode_declared_frames(ds, frames, beyond, held)
    except Exception as exc:  # pylint: disable=broad-except
        # The fallback walks the frames with pydicom's own generator, so
        # a buffer that generator refuses fails both decodes in one
        # sentence, which the row then said twice (#1089, the cohort's
        # `fewer_fragments_than_frames-short`). Said once. Still chained
        # from `exc`, which `entities._missing_decoder_words` walks.
        if (type(exc) is type(pydicom_error)  # pylint: disable=unidiomatic-typecheck
                and str(exc) == str(pydicom_error)):
            kind = (ValueError if isinstance(pydicom_error, ValueError)
                    else RuntimeError)
            raise kind(f"{pydicom_error}; imagecodecs could not decode it "
                       f"either, for the same reason") from exc
        raise refused(describe_exception(exc)) from exc

    # The handler sign-extends signed JPEG Lossless and JPEG-LS samples
    # from BitsStored, and a JPEG 2000 codestream whose signedness
    # contradicts PixelRepresentation is refused before any decoder; this
    # dtype check stays for any decode that still disagrees.
    representation = int(ds.PixelRepresentation)
    kind = "i" if representation == 1 else "u"
    if arr.dtype.itemsize * 8 != bits or arr.dtype.kind != kind:
        raise refused(
            f"it decoded to {arr.dtype}, where BitsAllocated {bits} and "
            f"PixelRepresentation {representation} declare "
            f"{np.dtype(f'{kind}{max(1, bits // 8)}')}") from pydicom_error

    rows, cols = int(ds.Rows), int(ds.Columns)
    samples = int(ds.SamplesPerPixel)
    shape = (rows, cols) + ((samples,) if samples > 1 else ())
    if frames > 1:
        shape = (frames,) + shape
    # Before the size check, and only when the sizes agree: a same-size
    # decode in another shape reshapes without complaint, so without
    # this it is stored as a different image (8x4 under a 4x8 header, or
    # a 4x4 RGB stream under a 4x12 MONOCHROME2 one). The size check
    # below keeps the other case, where the counts differ, in its words.
    if arr.shape != shape and arr.size == int(np.prod(shape)):
        raise refused(
            f"it decoded to shape {arr.shape}, where the header declares "
            f"{shape}") from pydicom_error
    if arr.size != int(np.prod(shape)):
        raise refused(
            f"it decoded {arr.size} samples, where {frames} frame(s) of "
            f"{rows}x{cols}x{samples} need {int(np.prod(shape))}") \
            from pydicom_error
    arr = arr.reshape(shape)
    if conversion is not None:
        # After every check, on the header's shape: the conversion reads
        # the last axis as the three samples.
        arr = convert_colour(arr, conversion)
    return np.ascontiguousarray(arr), stored_label


def _high_bit_mismatch(ds) -> Optional[dict]:
    """The facts for ingest's HighBit row, or None when HighBit is BitsStored - 1.

    PS3.5 8.1.1 requires HighBit to be BitsStored - 1. No decoder here
    reads HighBit, so a file that says otherwise is read exactly as a
    conformant one would be; `import_files` writes a `WARNING` row from
    what this returns, attached only once the decode has succeeded.

    A header rule, asked before the decode: it reads the Image Pixel module
    and, for a stream that carries its own precision, frame 0's first
    bytes. An icon item is asked the same, by `_decode_nested_pixels`, with
    the file's `file_meta` borrowed.

    Args:
        ds: The pydicom `Dataset` or item carrying the Image Pixel module.

    Returns:
        Optional[dict]: ``{bits_allocated, bits_stored, high_bit,
        pixel_representation, encapsulated, stream, precision,
        width_read}``: `stream` is `_stream_precision`'s name where
        `precision` was read from one (for a T.81 stream, only when it is
        wider than BitsStored), else None; `width_read` is that precision,
        or BitsStored. None when HighBit is BitsStored - 1, or when either
        element is absent or not an integer.
    """
    # Of no decoder, so a file decoded by Pillow and one decoded by
    # imagecodecs get one answer. JPEG Lossless returns right-aligned
    # samples by BitsStored (or by its stream's precision where wider),
    # JPEG-LS and JPEG 2000 by the stream's own precision, and pydicom
    # masks a native sample to its low BitsStored bits. A header that
    # cannot be compared makes no claim to compare.
    try:
        bits_stored = int(ds.BitsStored)
        high_bit = int(ds.HighBit)
    except (AttributeError, TypeError, ValueError):
        return None
    if high_bit == bits_stored - 1:
        return None
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    try:
        encapsulated = bool(ts is not None and ts.is_encapsulated)
    except (AttributeError, ValueError):
        encapsulated = False
    stream = precision = None
    if encapsulated and (ts in J2K_SYNTAXES or ts in JPEGLS_SYNTAXES
                         or ts in T81_SYNTAXES):
        stream, precision = _stream_precision(ts, _first_frame(ds))
        # A T.81 stream is read by its precision only where that is wider
        # than BitsStored; otherwise by BitsStored, and the row says
        # BitsStored.
        if (ts in T81_SYNTAXES and precision is not None
                and precision <= bits_stored):
            stream = precision = None
    return {
        "bits_allocated": getattr(ds, "BitsAllocated", None),
        "bits_stored": bits_stored,
        "high_bit": high_bit,
        "pixel_representation": getattr(ds, "PixelRepresentation", None),
        "encapsulated": encapsulated,
        "stream": stream,
        "precision": precision,
        "width_read": precision if precision is not None else bits_stored,
    }


def _first_frame(ds) -> bytes:
    """Frame 0 of an encapsulated `ds`, found through its offset tables.

    Args:
        ds: An encapsulated pydicom `Dataset`.

    Returns:
        bytes: Frame 0's bytes, or `b""` on any failure.
    """
    # `b""` rather than a raise: the decode refuses a bad buffer on its own
    # terms, and a header rule asked before the decode has no business
    # raising first. One read for both rules that look inside a stream
    # before decoding it -- `_high_bit_mismatch`'s precision and
    # `_lossy_compression_evidence`'s frame header, NEAR and wavelet -- so
    # frame 0 is the same bytes for both. Frame 0 speaks for the instance.
    try:
        return next(generate_frames(
            ds.PixelData, number_of_frames=1,
            extended_offsets=extended_offsets(ds)))
    except Exception:  # pylint: disable=broad-except
        return b""


def _precision_mismatch(ds, arr) -> Optional[dict]:
    """The facts for ingest's precision row, or None.

    A compressed stream states its own sample precision, and PS3.5 8.2.1
    directs that the stream's characteristics control the decompression
    where they contradict the Data Elements. Every door here reads such a
    stream by its precision, and `import_files` writes a `WARNING` row
    from what this returns. BitsStored is not rewritten: the graph keeps
    the declared value, and an export writes BitsStored from the samples.

    Args:
        ds: The decoded pydicom `Dataset`.
        arr (np.ndarray): The decode ingest stores.

    Returns:
        Optional[dict]: ``{bits_allocated, bits_stored, precision, stream,
        pixel_representation, sample}``, plain types, so it rides `meta`
        out of a spawned worker; `sample` is the one farthest outside
        BitsStored's range, and `precision` the widest declared frame's.
        None unless a JPEG 2000, JPEG-LS or T.81 decode holds a sample
        BitsStored cannot hold and the widest frame's precision satisfies
        `BitsStored < precision <= BitsAllocated`.
    """
    # Only where a decoded sample does not fit BitsStored. A stream wider
    # than BitsStored is the ordinary output of DCMTK's true-lossless
    # encoder (precision BitsAllocated for every 12-in-16 image), and when
    # every sample fits the disagreement changes no value and no export.
    # Above BitsAllocated no container holds the samples and the decode's
    # dtype check refuses the file; at or below BitsStored a sample that
    # does not fit was not put there by the stream. Every declared frame's
    # precision, so a wider frame behind a conformant frame 0 is reported.
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts is None or not (ts in J2K_SYNTAXES or ts in JPEGLS_SYNTAXES
                          or ts in T81_SYNTAXES):
        return None
    try:
        bits_allocated = int(ds.BitsAllocated)
        bits_stored = int(ds.BitsStored)
    except (AttributeError, TypeError, ValueError):
        return None
    signed = int(getattr(ds, "PixelRepresentation", 0) or 0) == 1
    sample = _sample_beyond(arr, bits_stored, signed)
    if sample is None:
        return None
    readings = [(stream, precision) for stream, precision
                in frame_precisions(ds) if precision is not None]
    if not readings:
        return None
    stream, precision = max(readings, key=lambda reading: reading[1])
    if not bits_stored < precision <= bits_allocated:
        return None
    return {
        "bits_allocated": bits_allocated,
        "bits_stored": bits_stored,
        "precision": precision,
        "stream": stream,
        "pixel_representation": getattr(ds, "PixelRepresentation", None),
        "sample": sample,
    }


def _in_pixel_overlays(ds) -> Optional[list]:
    """The overlays a header declares in Pixel Data's bits at or above BitsStored.

    An overlay group 60xx (even, `6000` to `601e`) whose Overlay Bits
    Allocated `(60xx,0100)` is above 1 and which has no Overlay Data
    `(60xx,3000)` keeps its plane in a bit of each Pixel Data sample, the
    one Overlay Bit Position `(60xx,0102)` names. At or above BitsStored,
    that bit is one the decode does not read (#755).

    Args:
        ds (pydicom.Dataset): The top-level dataset.

    Returns:
        Optional[list]: `(group, bit)` per such overlay, `group` as four
        lowercase hex digits; None when there is none or BitsStored is
        absent.
    """
    bits_stored = ds.get("BitsStored")
    if bits_stored is None:
        return None
    found = []
    for group in range(0x6000, 0x6020, 2):
        allocated = ds.get((group, 0x0100))
        position = ds.get((group, 0x0102))
        if allocated is None or position is None or (group, 0x3000) in ds:
            continue
        try:
            allocated, position = int(allocated.value), int(position.value)
        except (TypeError, ValueError):
            continue
        if allocated > 1 and position >= int(bits_stored):
            found.append((f"{group:04x}", position))
    return found or None


def _in_pixel_overlay_words(facts) -> str:
    """The `DATA_LOSS` row for `_in_pixel_overlays`' facts.

    Args:
        facts (dict): `overlays` (the `(group, bit)` list) and
            `bits_stored`.

    Returns:
        str: One sentence, naming no file.
    """
    overlays = facts["overlays"]
    if len(overlays) == 1:
        (group, bit), = overlays
        named = f"group {group} is declared in Pixel Data at bit {bit}"
    else:
        named = ("groups " + " and ".join(f"{group} at bit {bit}"
                                          for group, bit in overlays)
                 + " are declared in Pixel Data")
    return (f"Overlay {named}, at or above BitsStored "
            f"{facts['bits_stored']}: the decode reads BitsStored bits, so "
            f"the stored pixels and every export carry no overlay bits.")


def _sample_beyond(arr, bits_stored, signed) -> Optional[int]:
    """The sample farthest outside what BitsStored holds, or None when all fit.

    Unsigned, BitsStored holds `0 .. 2^BS - 1`; signed, `-2^(BS-1) ..
    2^(BS-1) - 1`.

    Args:
        arr (np.ndarray): The decoded samples, or None.
        bits_stored (int): The declared BitsStored.
        signed (bool): Whether PixelRepresentation is 1.

    Returns:
        Optional[int]: The farthest sample, or None when all fit, `arr` is
        None or empty, or `bits_stored` is below 1.
    """
    # Only the array's minimum and maximum, as Python integers, so a
    # 16-bit container cannot overflow the bound.
    if arr is None or arr.size == 0 or bits_stored < 1:
        return None
    if signed:
        low, high = -(1 << (bits_stored - 1)), (1 << (bits_stored - 1)) - 1
    else:
        low, high = 0, (1 << bits_stored) - 1
    lowest, highest = int(arr.min()), int(arr.max())
    beyond = [(highest - high, highest)] if highest > high else []
    if lowest < low:
        beyond.append((low - lowest, lowest))
    return max(beyond)[1] if beyond else None


def _precision_words(facts) -> str:
    """The precision row, from `_precision_mismatch`'s facts.

    Args:
        facts (dict): `_precision_mismatch`'s return value.

    Returns:
        str: One sentence for the `WARNING` row.
    """
    precision = facts["precision"]
    return (f"BitsStored {facts['bits_stored']} with BitsAllocated "
            f"{facts['bits_allocated']}, and the {facts['stream']}'s "
            f"precision is {precision}: read as right-aligned {precision}-bit "
            f"samples, as PS3.5 8.2.1 directs for a stream that contradicts "
            f"the Data Elements, and a sample reads {facts['sample']}, which "
            f"BitsStored {facts['bits_stored']} cannot hold; an export writes "
            f"BitsStored from the samples.")


def _samples_beyond_stream_precision(ds, arr) -> Optional[dict]:
    """The facts for ingest's over-precision row, or None.

    A lossless JPEG or a JPEG 2000 codestream states the sample precision
    every decoder reconstructs against (the SOFn `P` field
    `_jpeg_precision` reads, ITU-T T.81 B.2.2; the SIZ segment's for a
    codestream). Decoders disagree, silently, about a lossless JPEG whose
    samples exceed it: the imagecodecs fallback returns what the stream
    encodes, and pydicom with pylibjpeg-libjpeg saturates. Nothing is
    rewritten -- the samples are stored and exported as decoded -- and the
    row says another reader may read the file differently.

    A different question from `_precision_mismatch`'s (does a sample fit
    *BitsStored*), on the same syntax families; both rows can fire for one
    file. The row fires where imagecodecs decoded and not where a pydicom
    plugin did, since a clamped array always fits (`docs/codecs.md`).

    Args:
        ds: The decoded pydicom `Dataset`.
        arr (np.ndarray): The decode ingest stores.

    Returns:
        Optional[dict]: ``{precision, stream, sample, limit}``, plain
        Python ints and strings, so it rides `meta` out of a spawned
        worker. `precision` is the widest declared frame's, `sample` the
        one farthest outside it, and `limit` `2^precision - 1`, the most a
        clamping decoder reads. None when no sample is outside the
        precision, for any other syntax, or with no readable precision.
    """
    # Do not make the fallback saturate or mask to agree with the plugin:
    # saturating writes 4095 over the 4200 the stream encodes, altering
    # pixels to match another library's silent alteration, and masking
    # gives 104, which no door produces. Only T.81 lossless is known to
    # reach here in the shape: `jpegls_encode` masks into a `bitspersample`
    # (2026.10.10 on), and openjpeg's decode clamps what `jpeg2k_encode` wrote.
    ts = getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", None)
    if ts is None or not (ts in J2K_SYNTAXES or ts in JPEGLS_SYNTAXES
                          or ts in T81_SYNTAXES):
        return None
    if arr is None or arr.size == 0:
        return None
    readings = [(stream, precision) for stream, precision
                in frame_precisions(ds) if precision is not None]
    if not readings:
        return None
    # The **widest** declared frame, never frame 0's for all: a sample
    # from a wider frame behind a conformant frame 0 would be measured
    # against a precision it was not written at. `_precision_mismatch`
    # names the widest for the same reason.
    #
    # The known limit: one precision per instance, so a *narrow* frame's
    # own over-precision samples go unreported behind a wider sibling
    # (frame 0 at precision 8 holding 300 beside frame 1 at precision 12
    # gives `max` 12, and 300 fits it). Reporting it would need a
    # per-frame comparison, and so the frame axis this function is not
    # given, and a row that names a frame. The behaviour is pinned by a
    # test so the limit stays visible.
    stream, precision = max(readings, key=lambda reading: reading[1])
    if precision < 1:
        return None
    # The signed arm, T.81 only and only above the precision. One gate,
    # three families, three answers, from `_sign_extend`'s three call
    # sites in `imagecodecs_handler`:
    #
    # * Lossless T.81 (`.57`/`.70`): `_decode_frame` passes the stream's
    #   precision only when it is wider than BitsStored, so the extension
    #   width is `max(precision, BitsStored)` and a sample is masked back
    #   inside `[-2^(P-1), 2^(P-1) - 1]` only where BitsStored <= precision.
    #   Above it a negative can only have come from a pattern above
    #   `2^P - 1`, so the unsigned bound's low half is a true proxy for
    #   over-precision (a precision-12 stream reads `[-3992, 3570]` at
    #   BitsStored 13 and `[0, 4970]` at 16, against `[0, 4095]` on the
    #   plugin route; at BitsStored 12 it is masked and not visible
    #   here, which is why the fallback's decode reports it from the
    #   codec's array instead, `_masked_beyond_precision`, #682).
    # * `.50`/`.51` are in `T81_SYNTAXES` too, but their `_decode_frame` arm
    #   does no sign extension and no container widening. The arm is inert
    #   for them: the fallback's dtype check refuses a `uint8`/`uint16`
    #   decode under BitsAllocated 16 with PixelRepresentation 1 first, at
    #   BitsAllocated 8 only BitsStored == precision is legal and the gate's
    #   `BitsStored > precision` excludes it, and the plugin route has
    #   already clamped.
    # * JPEG-LS: `_decode_frame` passes the frame's precision
    #   unconditionally, so a signed sample is always inside
    #   `[-2^(P-1), 2^(P-1) - 1]` (an 8-bit 150 under BitsStored 16 reads
    #   -106: masking, not divergence). Never reported.
    # * JPEG 2000: a signed codestream's decoders return negatives directly,
    #   and a negative says nothing about precision (pydicom's
    #   `693_J2KR.dcm`: precision 14, BitsStored 16, `int16 [-2000, 2492]`
    #   on both routes); an unsigned codestream under PixelRepresentation 1
    #   is extended by `_against_pixel_representation` at the codestream's
    #   own precision, so nothing is outside it. Never reported.
    if int(getattr(ds, "PixelRepresentation", 0) or 0) != 0 and not (
            ts in T81_SYNTAXES
            and int(getattr(ds, "BitsStored", 0) or 0) > precision):
        return None
    # Precision P holds 0 .. 2^P - 1. `2^P` itself is beyond it, and that
    # one-value difference is the whole of this test. Two other bounds are
    # wrong: `[-2^(P-1), 2^(P-1) - 1]` fires on a conformant signed T.81
    # stream both routes read identically, and this unsigned bound without
    # the signed gate above fires on `693_J2KR.dcm`.
    limit = (1 << precision) - 1
    lowest, highest = int(arr.min()), int(arr.max())
    beyond = [(highest - limit, highest)] if highest > limit else []
    # The low half carries the T.81 BitsStored-13 case, where the high side
    # fits and only the negative is outside; it is also what makes the
    # signed gate testable, since without the gate a masked array's
    # negatives fall outside `[0, 2^P - 1]` at once.
    if lowest < 0:
        beyond.append((-lowest, lowest))
    if not beyond:
        return None
    return {
        "precision": precision,
        "stream": stream,
        "sample": max(beyond)[1],
        "limit": limit,
    }


def _beyond_precision_words(facts) -> str:
    """The over-precision row, from `_samples_beyond_stream_precision`'s facts.

    Args:
        facts (dict): `_samples_beyond_stream_precision`'s return value,
            or `imagecodecs_handler._masked_beyond_precision`'s (it carries
            `reads`), which `_masked_beyond_precision_words` speaks for.

    Returns:
        str: One sentence for the `WARNING` row.
    """
    if "reads" in facts:
        return _masked_beyond_precision_words(facts)
    # The words must not contain `precision is`, which is how
    # `_precision_words`' row is told apart, and do not repeat its opening.
    #
    # "declares a sample precision of N" is a fact about what this code
    # parsed. It does not say *where*: `_stream_precision` reads a SOFn, a
    # SOF55 or a SIZ segment, and a J2K codestream has no frame header.
    #
    # The clamp clause names the property, not the bound: "at most
    # `2^N - 1`" says nothing about a negative sample on the signed low
    # half, while "inside the range N bits can hold" is true of both
    # halves and either signedness, and describes what such a decoder
    # would read rather than claiming some decoder does. The file is not
    # called malformed; the row states the disagreement.
    precision = facts["precision"]
    return (f"The {facts['stream']} declares a sample precision of "
            f"{precision}, and a decoded sample reads {facts['sample']}, "
            f"which {precision} bits cannot hold. Read as decoded, and "
            f"exported as read; a decoder that clamps a sample to the "
            f"declared precision reads a value inside the range "
            f"{precision} bits can hold, so another reader may see "
            f"different values.")


def _masked_beyond_precision_words(facts) -> str:
    """The #682 row: a sample above the stream's precision, read from its low bits.

    "Read as decoded, and exported as read" would be false here: the codec
    returned the sample, and the sign extension read it from its low bits.
    Keeps "declares a sample precision of", which is how `_beyond_rows`
    and the report find the row, and never "precision is" (#622's).

    Args:
        facts (dict): `_masked_beyond_precision`'s, with `reads` and
            `width`.

    Returns:
        str: One sentence for the `WARNING` row.
    """
    precision, width = facts["precision"], facts["width"]
    return (f"The {facts['stream']} declares a sample precision of "
            f"{precision}, and encodes a sample of {facts['sample']}, which "
            f"{precision} bits cannot hold. Under Pixel Representation 1 "
            f"every sample is read from its low {width} bits and "
            f"sign-extended, so it reads {facts['reads']} here; a decoder "
            f"that clamps to the declared precision reads another value, "
            f"so another reader may see different values.")


#: The two transfer syntaxes whose frames are read for a DCT frame header.
#: The syntax names the frame's process and does not prove it: a lossless
#: SOF3 frame under either decodes bit-exact.
_DCT_SYNTAXES = frozenset({"1.2.840.10008.1.2.4.50",
                           "1.2.840.10008.1.2.4.51"})

#: SOFn for the DCT processes, each lossy by definition (ITU-T T.81 Table
#: B.1: baseline, extended and progressive, Huffman or arithmetic, and
#: their differential forms). 3, 7, 11 and 15 are the lossless processes.
_DCT_FRAME_TYPES = frozenset({0, 1, 2, 5, 6, 9, 10, 13, 14})


def _lossy_compression_evidence(ds) -> Optional[dict]:
    """The facts for ingest's LossyImageCompression row, or None.

    Ingest records (0028,2110) `01` where the pixel data proves lossy
    compression, because an export replaces the transfer syntax that was
    otherwise the only record of the loss:

    - a JPEG frame header of a DCT process (`_jpeg_frame_type`, SOF0, 1,
      2, 5, 6, 9, 10, 13 or 14), under JPEG Baseline `.50` or Extended
      `.51`;
    - a JPEG-LS scan whose NEAR is above 0 (`_jpegls_near`), under any
      JPEG-LS syntax;
    - a JPEG 2000 codestream using the 9-7 irreversible wavelet
      (`_j2k_irreversible`), under any JPEG 2000 or HTJ2K syntax.

    A syntax alone is not evidence, and a stream with no readable frame
    header, NEAR or COD claims nothing. A reversible codestream truncated
    at a lossy rate is not recorded: its header cannot show it.

    Args:
        ds: The pydicom `Dataset` being ingested.

    Returns:
        Optional[dict]: ``{declared, syntax, evidence, value}``:
        `declared` is the value the source carried (None when absent; a
        list for a multi-valued one), `evidence` is "dct", "near" or
        "irreversible", and `value` the frame header's SOF number or the
        NEAR. Plain types only, so it rides `meta` out of a spawned
        worker. None when the source already declares `01` or the pixel
        data proves nothing.
    """
    # PS3.3 C.7.6.1.1.5: `01` "conveys that the Image has undergone lossy
    # compression", and "once this value has been set to 01 it shall not
    # be reset". A false `01` can never be withdrawn, so only evidence
    # counts: `.81` at NEAR 0, `.91`/`.203` with the reversible wavelet and
    # a SOF3 frame under `.50`/`.51` are lossless in fact. A declared `01`
    # is the record and is never touched; a declared `00` or any other
    # value is replaced, which is not a reset of `01`.
    declared = ds.get("LossyImageCompression")
    if declared is not None and str(declared).strip() == "01":
        return None
    ts = str(getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", "")
             or "")
    if ts in _DCT_SYNTAXES:
        frame_type = _jpeg_frame_type(_first_frame(ds))
        if frame_type not in _DCT_FRAME_TYPES:
            return None
        evidence, value = "dct", frame_type
    elif ts in JPEGLS_SYNTAXES:
        near = _jpegls_near(_first_frame(ds))
        if near is None or near <= 0:
            return None
        evidence, value = "near", near
    elif ts in J2K_SYNTAXES:
        if _j2k_irreversible(_first_frame(ds)) is not True:
            return None
        evidence, value = "irreversible", None
    else:
        return None
    if isinstance(declared, MultiValue):
        declared = [str(v) for v in declared]
    elif declared is not None:
        declared = str(declared)
    return {"declared": declared, "syntax": ts, "evidence": evidence,
            "value": value}


def _lossy_compression_words(facts) -> str:
    """The LossyImageCompression row, from `_lossy_compression_evidence`.

    Value-free: the only values quoted are the element's own code, capped
    at a Code String's length, and a NEAR integer. Names no file.

    Args:
        facts (dict): `_lossy_compression_evidence`'s return value.

    Returns:
        str: One sentence for the row, pipes escaped.
    """
    declared = facts["declared"]
    lead = ("is absent" if declared is None
            else f"declares {_cs_quoted(declared)}")
    uid = facts["syntax"]
    if facts["evidence"] == "dct":
        why = (f"its JPEG frame header is SOF{facts['value']}, a DCT process, "
               f"which is lossy by definition ({uid})")
    elif facts["evidence"] == "near":
        why = (f"its JPEG-LS scan declares NEAR {facts['value']}, where 0 is "
               f"lossless ({uid})")
    else:
        why = (f"its JPEG 2000 codestream uses the irreversible 9-7 wavelet "
               f"({uid})")
    return (f"LossyImageCompression (0028,2110) {lead}, and this file's "
            f"pixel data is lossy-compressed: {why}. Recorded as 01 at "
            f"ingest, so an export carries it (PS3.3 C.7.6.1.1.5: 01 conveys "
            f"that the image has undergone lossy compression, and once set "
            f"it shall not be reset). The samples are unchanged."
            ).replace("|", "\\|")


def _high_bit_words(facts) -> str:
    """The HighBit row, from `_high_bit_mismatch`'s facts.

    Names no file: the row's entity is the SOP Instance UID, and a source
    folder may be named for the patient.

    Args:
        facts (dict): `_high_bit_mismatch`'s return value.

    Returns:
        str: One sentence for the `WARNING` row, pipes escaped.
    """
    bits_stored = facts["bits_stored"]
    head = (f"HighBit {facts['high_bit']} with BitsStored {bits_stored} "
            f"and BitsAllocated {facts['bits_allocated']}: PS3.5 8.1.1 "
            f"requires HighBit to be BitsStored - 1. ")
    if not facts["encapsulated"]:
        # pydicom's mask stays. Samples genuinely stored in bits 4..15
        # come back wrapped; they cannot be told apart from a right-aligned
        # frame with overlay bits above BitsStored.
        read = f"Read as pydicom reads it: the low {bits_stored} bits of each sample"
        if facts["pixel_representation"] == 1:
            read += ", sign-extended"
    elif facts["stream"] is not None:
        read = (f"Read as right-aligned {facts['width_read']}-bit samples "
                f"(the {facts['stream']}'s precision {facts['precision']})")
    else:
        read = (f"Read as right-aligned {bits_stored}-bit samples "
                f"(BitsStored {bits_stored})")
    return (head + read + "; HighBit is not an input to this decode, and an "
            "export writes HighBit as BitsStored - 1.").replace("|", "\\|")


def _item_path_words(path) -> str:
    """A nested item's path as a row reads it: `0008,1140[3] > 0088,0200[0]`.

    Args:
        path (tuple): `(sequence_tag, index)` steps, as `iter_item_tree`
            yields them.

    Returns:
        str: The steps joined with ``" > "``.
    """
    return " > ".join(f"{tag}[{index}]" for tag, index in path)


def _nested_row_prefix(tag, vr, path) -> str:
    """How every ingest row about a nested pixel element begins.

    One spelling for the offset-table row and the HighBit row, so the
    two rows about one icon name it the same way.

    Args:
        tag (str): The element's `"gggg,eeee"` tag.
        vr (str): Its VR.
        path (tuple): The item path, as `_item_path_words` takes it.

    Returns:
        str: The prefix, ending in `": "`.
    """
    return f"Standard tag {tag} ({vr}) at {_item_path_words(path)}: "


def _byte_order_words(kind, path, tag, vr, length, word) -> str:
    """The byte-order row: what a big-endian value's byte order could not become.

    One per `unconverted` entry (see `_stored_byte_order`), keyed on the
    entry's `kind` and never on its tag. The row carries a tag, a VR and a
    length, never a value. It says the bytes were kept, not that they
    were exported: `remove_private_tags=True` deletes a private element at
    `anonymize()`.

    Args:
        kind (str): `"un"`, `"no-bits"`, `"ob"`, `"ob-value"`,
            `"no-width"`, `"bad-width"`, or anything else for a ragged
            value.
        path (tuple): The item path, empty at the root.
        tag (str): The element's `"gggg,eeee"` tag.
        vr (str): Its VR.
        length (int): The value's length in bytes.
        word: What the kind's row needs: the declared bits for `"ob"`;
            `(sibling name, width)` for `"ob-value"` and `"bad-width"`; the
            sibling's name for `"no-width"`; the word size for a ragged
            value; unused (None) for `"un"` and `"no-bits"`.

    Returns:
        str: One sentence for the row.
    """
    scope = "Private" if int(tag[:4], 16) % 2 else "Standard"
    where = f" at {_item_path_words(path)}" if path else ""
    head = (f"{scope} tag {tag} ({vr}){where}: {length} bytes read from a "
            f"big-endian source")
    kept = "The bytes were kept in the byte order they were read in."
    if kind == "un":
        return (f"{head} whose value representation is UN, so the word "
                f"size and byte order are unknown. {kept}")
    if kind == "no-bits":
        return (f"{head} with no usable Waveform Bits Allocated, so the "
                f"sample width and byte order are unknown. {kept}")
    if kind == "ob":
        # `word` carries the declared bits for this kind: an OB value has
        # no word, which is the whole reason for the row.
        return (f"{head} whose value representation is OB, which has no "
                f"byte order, while the waveform declares {word} bits a "
                f"sample, so the sample's byte order cannot be "
                f"established. {kept}")
    if kind == "ob-value":
        named, width = word
        return (f"{head} whose value representation is OB, which has no "
                f"byte order, while {named} declares {width}-byte values, "
                f"so its byte order cannot be established. {kept}")
    if kind == "no-width":
        return (f"{head} with no usable {word}, so the value width and "
                f"byte order are unknown. {kept}")
    if kind == "bad-width":
        named, width = word
        return (f"{head} are not a whole number of the {width}-byte values "
                f"{named} declares. {kept}")
    return (f"{head} are not a whole number of {word}-byte words. The "
            f"whole words were converted to little-endian; the trailing "
            f"{length % word} byte(s) were kept as read.")


def _nested_item_syntax(transfer_syntax, item_ds, tag_str) -> str:
    """The transfer syntax a nested pixel element is encoded under.

    The file's, unless the file's is encapsulated and the element has a
    defined length: then the element is native, and is read as Explicit
    VR Little Endian, which is every encapsulated syntax's native
    encoding. An undefined-length element inside a native file is left
    under the file's syntax, and its decode fails into the loss row.

    Args:
        transfer_syntax (str): The file's transfer syntax UID.
        item_ds: The pydicom sequence item holding the element.
        tag_str (str): The element's `"gggg,eeee"` tag.

    Returns:
        str: The transfer syntax UID to decode the element under.
    """
    # PS3.5 A.4 lets an icon be compressed or not whatever the file
    # carries, and an encapsulated value is always undefined-length, so the
    # element's own length is how a reader tells. A `use_compression=True`
    # export writes its icon native inside a JPEG 2000 file; read under the
    # file's syntax, that icon would fail the decode and be dropped.
    try:
        encapsulated = pydicom.uid.UID(transfer_syntax).is_encapsulated
    except (ValueError, AttributeError):
        return transfer_syntax
    if not encapsulated:
        return transfer_syntax
    group, element = (int(x, 16) for x in tag_str.split(','))
    elem = item_ds.get(Tag(group, element))
    if elem is None or getattr(elem, "is_undefined_length", True):
        return transfer_syntax
    return str(pydicom.uid.ExplicitVRLittleEndian)


def _decode_nested_pixels(ds, candidates, dropped, instance, *,
                          offset_tables, high_bits, precisions,
                          beyond_precisions) -> list:
    """Decode every nested (7fe0,0010) `populate_attrs` collected.

    Runs in `ingest_worker`, immediately after the walk that produced
    `candidates` and in the same process, because decoding needs the
    enclosing pydicom `Dataset` and nothing pydicom-shaped may cross a
    process boundary. Each candidate is either carried (decoded to raw,
    interleaved samples, as the top level stores them) or appended to
    `dropped`; a candidate whose item's transfer syntax is not in
    `_CARRIABLE_TRANSFER_SYNTAXES` is dropped undecoded. For a carried
    icon, the item's PlanarConfiguration is set to 0 -- when it declared 1,
    and when it was absent or empty under more than one sample, which
    also records `PLANAR_INFERRED_ATTR` on the item (#1134), and when it
    declared another value under a syntax whose stream fixes the layout,
    which records `PLANAR_OVERRIDDEN_ATTR` (#1137) -- and its
    Photometric Interpretation to the decoded colour space on the graph
    (`set_attr`, only on a difference). A failed decode never refuses the
    file.

    Args:
        ds (pydicom.Dataset): The enclosing dataset, for its `file_meta`.
        candidates (list): `(path, tag, vr, enclosing_ds)` tuples.
        dropped (list): Appended to with `(tag, vr, path)` for every
            candidate not carried, so the parent files its `DATA_LOSS` row
            naming the item (#1082). `populate_attrs`' own entries in the
            same list are `(tag, vr)`.
        instance (Instance): The graph this walk just built, so a carried
            icon's descriptors can be corrected on its own item.
        offset_tables (list): Appended to with `(path, tag, vr, counted,
            kind)` for every candidate whose offset table disagrees with
            its NumberOfFrames, `kind` being "excess" (carried,
            truncated to the declared frames) or "fewer" (not carried, and
            not also appended to `dropped`). `import_files` writes the row
            for each.
        high_bits (list): Appended to with `(path, tag, vr, facts)` for
            every **carried** candidate whose HighBit is not BitsStored - 1,
            `facts` being `_high_bit_mismatch`'s. A candidate that is not
            carried appends nothing.
        precisions (list): Appended to with `(path, tag, vr, facts)` for
            every **carried** candidate with a sample its BitsStored
            cannot hold from a stream wider than it, `facts` being
            `_precision_mismatch`'s.
        beyond_precisions (list): Appended to with `(path, tag, vr, facts)`
            for every **carried** candidate with a decoded sample its own
            stream's declared precision cannot hold, `facts` being
            `_samples_beyond_stream_precision`'s.

    Returns:
        list: `(path, terminal_tag, vr, raw_bytes, sha256)` per carried
        payload. The VR travels because `import_files` may still have to
        report the element (there is no sidecar on the callers that pass a
        bare `DicomStore`).
    """
    # This function owns the carried/reported decision for its candidates:
    # `populate_attrs` routed them here *instead of* into `dropped`. Do not
    # teach `_is_routed` to answer True for a nested (7fe0,0010) instead: a
    # failed decode would then be reported as routed and its loss row
    # would vanish.
    #
    # Encapsulated fragments are never carried verbatim: the export writes
    # Implicit VR Little Endian with raw bytes, and fragments there would
    # make an icon no reader can decode under a syntax that says there are
    # no fragments. A "fewer" offset-table candidate is kept out of
    # `dropped` because that row would give the wrong reason for the loss;
    # a loss row that guessed the VR could not be checked against the
    # file, which is why the VR travels with each entry.
    if not candidates:
        return []

    carried = []
    transfer_syntax = str(
        getattr(getattr(ds, "file_meta", None), "TransferSyntaxUID", "") or "")

    for path, tag_str, vr, item_ds in candidates:
        item_syntax = _nested_item_syntax(transfer_syntax, item_ds, tag_str)
        if item_syntax not in _CARRIABLE_TRANSFER_SYNTAXES:
            dropped.append((tag_str, vr, path))
            continue

        try:
            # pydicom cannot decode a sequence item's pixel data on its own
            # -- `icon.pixel_array` raises `AttributeError: Unable to decode
            # the pixel data as the dataset's 'file_meta' has no (0002,0010)
            # 'Transfer Syntax UID'`. So the item is given one: the file's,
            # when the item is encoded as the file is (which decodes
            # correctly through RLE encapsulation); otherwise a native one
            # (`_nested_item_syntax`). An icon does NOT share the file's
            # transfer syntax by construction -- PS3.5 A.4 lets it be
            # native inside a compressed file, and this library's own
            # compressed export writes exactly that.
            if item_syntax == transfer_syntax:
                item_ds.file_meta = ds.file_meta
            else:
                item_ds.file_meta = FileMetaDataset()
                item_ds.file_meta.TransferSyntaxUID = item_syntax
            # The top level's offset-table check, at this depth. After the
            # borrow, because it reads the transfer syntax off
            # `file_meta`. An excess is truncated to the declared frames,
            # as at the top level; otherwise pydicom returns every frame
            # the table names, and the icon would be carried whole under a
            # header declaring fewer, with no row at ingest and an export
            # that then drops it blaming an Integrity Error. Fewer than
            # declared is not carried: there is no frame for the ones the
            # table does not name. Neither refuses the file -- an icon is
            # not a reason to lose the instance.
            counted = offset_table_frame_count(item_ds)
            decode_kwargs = {}
            if counted is not None and counted[0] != counted[1]:
                if counted[0] < counted[1]:
                    offset_tables.append((path, tag_str, vr, counted,
                                          "fewer"))
                    continue
                decode_kwargs["allow_excess_frames"] = False
                # The top level's RLE frame-count keyword, at this depth:
                # without it an icon with an empty table and excess RLE
                # fragments gets the row and then still joins its fragments.
                if read_one_per_fragment(counted[3]):
                    decode_kwargs["number_of_frames"] = counted[0]
            # The top level's HighBit header rule, at this depth.
            # After the borrow, because it reads the transfer syntax off
            # `file_meta`; asked before the decode, as at the top level,
            # and kept below only once the decode has succeeded.
            facts = _high_bit_mismatch(item_ds)
            # The top level's Planar Configuration inference, at this
            # depth (#1134). Asked before the decode, which supplies the
            # element on `item_ds`, and recorded below only on carry.
            item_planar = _planar_configuration_to_infer(item_ds)
            # And its override (#1137), asked before the decode for the
            # same reason, recorded below only on carry.
            item_override = _planar_configuration_to_override(item_ds)
            arr, decoded_pi = _decode_pixels(item_ds, **decode_kwargs)
            # Asked of the decoded samples, so after the decode;
            # inside the borrow, because it walks the frames by the
            # borrowed transfer syntax.
            precision = _precision_mismatch(item_ds, arr)
            beyond = _samples_beyond_stream_precision(item_ds, arr)
            if decode_kwargs:
                offset_tables.append((path, tag_str, vr, counted, "excess"))
        except Exception:  # pylint: disable=broad-except
            # Every reason a decode can fail takes the same route: a loss
            # row. Not the `return ... "Decompression Failed"` the
            # top-level arm takes -- an icon that will not decode is not a
            # reason to refuse the file, and the instance is otherwise
            # ingested as if the icon were not carried.
            dropped.append((tag_str, vr, path))
            continue
        finally:
            # The borrow is for the decode only. `ds` is walked again below
            # for waveforms, and a sequence item left carrying a `file_meta`
            # is a shape nothing else in this codebase expects.
            if "file_meta" in item_ds.__dict__:
                del item_ds.__dict__["file_meta"]

        raw = arr.tobytes()
        carried.append(
            (path, tag_str, vr, raw, hashlib.sha256(raw).hexdigest()))
        if facts is not None:
            high_bits.append((path, tag_str, vr, facts))
        if precision is not None:
            precisions.append((path, tag_str, vr, precision))
        if beyond is not None:
            beyond_precisions.append((path, tag_str, vr, beyond))

        # The same correction the top-level arm makes, for the same reason:
        # pydicom de-planarises on read, so the bytes are interleaved
        # whatever the source declared. Leaving a nested
        # PlanarConfiguration of 1 in place would export interleaved bytes
        # under a planar declaration -- a colour icon read as garbage by a
        # conformant reader, which is worse than dropping it. Isocenter
        # holds and stores pixels interleaved, always; see
        # `SidecarPixelLoader.__call__`.
        target = resolve_item_path(instance, path)
        if target is not None and target.attributes.get("0028,0006") == 1:
            target.set_attr("0028,0006", 0)
        # And a colour icon with no Planar Configuration, or an empty one,
        # carried as 0 with the key, as at the top level (#1134). Without
        # the `set_attr` the icon would be exported with no (0028,0006).
        if target is not None and item_planar is not None:
            target.set_attr("0028,0006", 0)
            target.attributes[PLANAR_INFERRED_ATTR] = item_planar
        # And a colour icon declaring a value other than 0 under a syntax
        # whose stream fixes the layout, carried as 0 with its key (#1137).
        if target is not None and item_override is not None:
            target.set_attr("0028,0006", 0)
            target.attributes[PLANAR_OVERRIDDEN_ATTR] = item_override
        # And the colour space, for the same reason the top-level arm
        # corrects it: the bytes above are whatever pydicom
        # decoded to, and the item's declared label is not consulted by
        # that decode. Only on difference, so a monochrome or RGB icon
        # bumps no revision.
        if target is not None and target.attributes.get("0028,0004") != decoded_pi:
            target.set_attr("0028,0004", decoded_pi)

    return carried


#: The reason a file is failed with when its parsed result could not be
#: pickled back to the parent. A constant because tests match its prefix
#: and the CHANGELOG quotes it.
_UNCROSSABLE_RESULT = ("Its parsed result could not be returned from the "
                       "ingest worker")

#: The reason a file is failed with when a worker process ended with it not
#: yet returned, and then a fresh one-worker pool, which had run a trivial
#: task and nothing else, ended on this file as the first it was given.
#: Every clause is what happened, and nothing more: the first death
#: is not claimed to have been on this file, because at full width it
#: cannot be known. The exception is appended in parentheses. A constant
#: because tests match its prefix and the CHANGELOG quotes it.
_WORKER_ENDED_READING = (
    "An ingest worker process ended before this file was returned, and a "
    "fresh worker process given this file alone, as its first file, ended "
    "while reading it")

#: The reason for every file left when a fresh worker process could not
#: run even a trivial task, so no file is to blame and none is retried.
#: The pool does not say why a worker ended, so this names the causes
#: that end one this early rather than choosing among them; the first is
#: a script with no main guard whose re-imported copy raises in the child
#: (README).
_NO_INGEST_WORKER_STARTS = (
    "Not read: a fresh ingest worker process ended before it could read "
    "any file, so the failure is not this file's. A script that opens a "
    "Session outside an `if __name__ == \"__main__\":` guard does this, "
    "and so does a worker process that cannot import isocenter or is "
    "killed as it starts")


#: The reason a file is failed with when a pool was stopped once already
#: while this call waited on it past the time bound, and then a fresh
#: one-worker pool, which had run a trivial task and nothing else, did not
#: return it within the bound as the first file it was given (#673; owner
#: rulings Q7, Q8). Takes
#: `bound`. A constant because tests match its prefix and the CHANGELOG
#: quotes it.
_RAN_PAST_THE_BOUND = (
    "An ingest worker process was stopped while this file was not returned "
    "within the {bound:g} s bound (ISOCENTER_TASK_TIMEOUT), and a fresh "
    "worker process given this file alone, as its first file, did not "
    "return it within the bound either and was stopped")

# The least time a one-at-a-time round's trivial task gets is
# `parallel._CANARY_FLOOR_S`, read there at call time (#668 moved it, so the
# slot pool's canary and this one have one place to patch).


def _failed_result(fp, reason):
    """`ingest_worker`'s tuple for a failed file, built in the parent.

    The shape `import_files`' result loop unpacks, so a file the retry
    rejects takes the loop's ordinary `err is not None` arm: one
    `_record_failure`, one `ERROR` row, in the file's own slot.

    Args:
        fp (str): The file's path.
        reason (str): The failure reason for the row.

    Returns:
        tuple: `({'path': fp}, None, None, None, None, None, None, reason)`.
    """
    return ({'path': fp}, None, None, None, None, None, None, reason)


def _ingest_results(files, executor, strategy, on_executor_broken=None):
    """`ingest_worker`'s result for each of `files`, in order, past a dead worker.

    Round 0 dispatches every file on `executor`. When a worker process
    **ends** -- `BrokenProcessPool`, the out-of-memory killer, a decoder
    crash, `SIGKILL` -- the results already returned are kept and the
    files not yet returned are read again on fresh spawned pools, first
    `2W+1` of them one at a time behind a trivial task. Only a worker that
    dies on the first file after that task blames the file, which is
    yielded as failed with `_WORKER_ENDED_READING`. If two fresh pools in
    a row die on the trivial task, every file left is yielded as failed
    with `_NO_INGEST_WORKER_STARTS` and the generator stops. Each retry
    logs a `WARNING` line. The generator always ends.

    Args:
        files (list): File paths to read.
        executor: The session's shared pool, or `None` for
            `run_parallel`'s own, for round 0.
        strategy: The `run_parallel` strategy for round 0; retries run one
            file per task with no progress bar.
        on_executor_broken (callable, optional): Called once with
            `executor` when round 0's pool -- the caller's -- breaks, so
            that the caller can replace it. It is called from inside the
            caller's iteration, so it must only record. The pools built
            here are shut down here.

    Yields:
        tuple: `ingest_worker`'s result tuple for each file, in order, or
        `_failed_result`'s for a file blamed or not read.

    Raises:
        Exception: Any failure of the pool that is not a dead worker
            (`RuntimeError: cannot schedule new futures after shutdown` is
            the reachable one), as the pool raised it.
    """
    # Not every pool failure becomes rows: on a script with no main guard,
    # the re-imported copies would write `ERROR` rows into the parent's
    # store. Only `BrokenProcessPool` is about these files.
    #
    # The bound. Every round after the first is one of three kinds, and
    # each either consumes a file or is followed by one that must: a
    # one-at-a-time round whose trivial task ran consumes at least one
    # file (the whole batch, the first file, named, or the `delivered >= 1`
    # files returned before the one it died on); one whose trivial task
    # died consumes none and is followed by at most one more such round
    # before the generator returns; a full-width round that dies is always
    # followed by a one-at-a-time round, and one that does not die
    # consumes its whole batch. So between two files consumed there are at
    # most three rounds. No retry count and no variable.
    logger = get_logger()
    # Rounds after the first draw no progress bar and repeat no
    # recycling-override line:
    # `run_parallel` reads both fields on every call even when `executor=`
    # is given, so each round would otherwise draw a new "Ingesting" bar
    # (a death reads as a bar stopping short, then one per round) and
    # announce the recycling override again. The `WARNING` below
    # announces the retry instead.
    #
    # And one file per task, whatever `ISOCENTER_CHUNKSIZE` says -- the
    # variable is not "honoured" here on purpose. `_resolve_strategy` lets
    # it override `import_files`' explicit 1, and `executor.map` sends a
    # chunk to a worker as one task: a death anywhere in the chunk loses
    # every result in it, so "the first file not returned" is the chunk's
    # first file, not the one the worker died on, and a good file beside a
    # fatal one would be rejected. Round 0 keeps the caller's
    # chunk size; a chunked death there can put the fatal file past the
    # 2W+1 files below, which costs a round, never a file.
    retry_strategy = dataclasses.replace(
        strategy, show_progress=False, threads_request_overridden_by=None,
        chunksize=1)
    # One bound for every round of this call, so each round and the row it
    # writes name the same one (#673). Round 0, on the shared pool, is timed
    # by how long this call waits on one file (`parallel._HeadWatch`), which
    # accuses no file: a stop there writes no row and sends the files not
    # yet returned to the one-at-a-time rounds below, where one worker
    # reads one file and the same watch is exact (owner ruling Q9). A file
    # is rejected only at its second stop, and only when that stop is in a
    # one-at-a-time round with the file first (owner ruling Q8).
    bound = resolve_task_timeout()
    # Every file a stop was made on: the file the call was waiting on when
    # a watch fired. Never inferred from the round alone -- a
    # one-at-a-time round entered on a death, not on a stop, holds a file
    # no stop has been made on yet, and its first stop is its first.
    stopped_once = set()
    canary_floor = _parallel._CANARY_FLOOR_S  # pylint: disable=protected-access
    canary_bound = None if bound is None else max(bound, canary_floor)
    pending = list(files)
    first = True
    alone = 0          # > 0: read this many of `pending` one at a time
    canary_deaths = 0  # trivial tasks that died in a row; two stop it
    while pending:
        pool = None
        failure = None
        cannot_start = None
        delivered = 0
        # Whether the round ended with nothing in flight. Any other way out
        # (Ctrl-C, a reader that stops, a trivial task that never returned)
        # leaves a worker that may never return, and `shutdown(wait=True)`
        # would wait on it for good (#673).
        settled = False
        try:
            if first:
                round_executor, batch = executor, pending
                round_strategy = strategy
            else:
                # A spawned `ProcessPoolExecutor`, built here, never
                # `run_parallel(executor=None)`: that path is threads on
                # 3.14t, where a file that ends its process ends the
                # parent with it, and the recycling pool under
                # `ISOCENTER_MAX_TASKS_PER_CHILD`, which fails the whole
                # stream on a killed worker (#887). The spawn pin and the
                # initializer are the shared pool's, through the one
                # helper (#667); `disable_gc` is the strategy's.
                pool = new_spawn_process_pool(
                    1 if alone else strategy.max_workers,
                    disable_gc=strategy.disable_gc)
                round_executor = pool
                round_strategy = retry_strategy
                batch = pending[:alone] if alone else pending
                if alone:
                    # The canary, and it is what lets a row blame a file.
                    # A worker that cannot start dies on whatever it is
                    # handed first; without this task ahead of the batch,
                    # that is a file, and every file in turn would be
                    # named as the one that ends a worker. `os.getpid` is
                    # a builtin: it pickles by reference and touches no
                    # file.
                    try:
                        pool.submit(os.getpid).result(timeout=canary_bound)
                        canary_deaths = 0
                    except BrokenProcessPool as exc:
                        cannot_start = exc
                    except concurrent.futures.TimeoutError:
                        # A worker that cannot run `os.getpid` in that time
                        # is stuck starting, not reading: counted as one
                        # that cannot start. The `finally` ends it.
                        cannot_start = TimeoutError(
                            f"a trivial task did not return within "
                            f"{canary_bound:g} s")
            if cannot_start is None:
                # `yield_exceptions=True` changes nothing for a file that
                # raises -- `ingest_worker` catches its own exceptions --
                # and is here for the pool's own failure, which it yields
                # once, as the last value, instead of raising it.
                for result in run_parallel(ingest_worker, batch,
                                           executor=round_executor,
                                           return_generator=True,
                                           ordered=True,
                                           yield_exceptions=True,
                                           strategy=round_strategy,
                                           task_timeout=bound):
                    if isinstance(result, _TaskDidNotFinish):
                        # Only the slot pool makes this: a direct
                        # `import_files(executor=None)` under
                        # `ISOCENTER_MAX_TASKS_PER_CHILD`. That pool has
                        # already run the file once more, alone, as the
                        # first task of a fresh worker, and stopped it a
                        # second time (Q8): the file's rejection, in its
                        # place. Read as the pool's own failure, it raised
                        # out of the import and lost every file.
                        delivered += 1
                        yield _failed_result(
                            result.item,
                            _RAN_PAST_THE_BOUND.format(bound=bound))
                        continue
                    if isinstance(result, Exception):
                        failure = result
                        break
                    delivered += 1
                    yield result
                settled = True
        finally:
            if pool is not None:
                if settled:
                    # Every worker answered or ended: nothing to wait on.
                    pool.shutdown(wait=True, cancel_futures=True)
                else:
                    stop_process_pool(pool)
        if cannot_start is not None and not canary_deaths:
            # Once is not "no worker can start": a worker killed as it
            # started for a reason of the moment would otherwise cost every
            # file left, good ones included. One more fresh pool; a second
            # death in a row is the answer.
            canary_deaths = 1
            logger.warning(
                "A fresh ingest worker process ended before it could run "
                "anything (%s); trying once more on another.",
                describe_exception(cannot_start))
            continue
        if cannot_start is not None:
            logger.warning(
                "A fresh ingest worker process ended before it could run "
                "anything (%s); not reading the %d file(s) left.",
                describe_exception(cannot_start), len(pending))
            for fp in pending:
                yield _failed_result(fp, _NO_INGEST_WORKER_STARTS)
            return
        if failure is not None and not isinstance(failure, BrokenProcessPool):
            raise failure
        if (failure is not None and first and executor is not None
                and on_executor_broken is not None):
            on_executor_broken(executor)
        first = False
        stopped_before = False
        if isinstance(failure, _RanPastTheBound) and delivered < len(batch):
            # Ordered, so the result waited on is `batch[delivered]`.
            held = batch[delivered]
            stopped_before = held in stopped_once
            stopped_once.add(held)
        if failure is None:
            pending = pending[len(batch):]
            alone = 0
            continue
        if alone and delivered:
            # The worker died after returning `delivered` files of this
            # round, so it had read other files first: the death may be
            # theirs, or its own -- a leak that ends it on its Nth read, a
            # thread that ends it after a result -- and not the held
            # file's. Blaming it would write "given this file alone, as its
            # first file" for a file that was neither, and leave a good file
            # out of the store. Start a new one-at-a-time round at that file
            # instead, on a fresh pool, with no row.
            # `alone` stays >= 1, because a failure means the batch did not
            # all come back; this round consumed `delivered` >= 1 files,
            # which is what keeps the bound.
            pending = pending[delivered:]
            alone -= delivered
            logger.warning(
                "An ingest worker process ended again (%s) after returning "
                "%d file(s) one at a time; reading on from the file it held, "
                "first on another fresh worker.",
                describe_exception(failure), delivered)
            continue
        if alone and isinstance(failure, _RanPastTheBound) \
                and not stopped_before:
            # One worker, behind the canary, and this file first, so the
            # stop is this file's own; but its first (owner ruling Q8). A
            # one-at-a-time round entered on a death reaches here. Read it
            # again, first, on another fresh worker, with no row.
            logger.warning(
                "An ingest worker process given one file alone was stopped "
                "past the %g s bound (ISOCENTER_TASK_TIMEOUT); reading that "
                "file once more, first, on another fresh worker before it is "
                "reported.", bound)
            continue
        if alone and isinstance(failure, _RanPastTheBound):
            # One worker, behind the canary, and this file first: the file
            # it was stopped on is the file not returned in time, a second
            # time (#673). Its own row; never `_WORKER_ENDED_READING`, which
            # says the worker ended on its own.
            yield _failed_result(batch[0],
                                 _RAN_PAST_THE_BOUND.format(bound=bound))
            pending = pending[1:]
            alone = 0
            continue
        if alone:
            # One worker, and it had run the canary and nothing else: the
            # first file not returned is the file it died on. That rests on two CPython
            # internals, read in `concurrent/futures/process.py` and
            # `multiprocessing/queues.py` on 3.12.14 and 3.14.7t: the
            # result queue is a `SimpleQueue`, whose `put` writes the
            # whole result to the pipe before the worker takes its next
            # task (no feeder thread), and the manager reads a ready
            # result before it treats a dead worker's sentinel as broken.
            # A future CPython that put the result path behind a feeder
            # thread would blame the file before the fatal one; a
            # per-file `submit` here would make this exact by
            # construction, at the cost of a second copy of
            # `run_parallel`'s exception handling.
            yield _failed_result(
                batch[0], f"{_WORKER_ENDED_READING} "
                          f"({describe_exception(failure)})")
            pending = pending[1:]
            alone = 0
            continue
        pending = pending[delivered:]
        # 2W+1 because the stdlib moves at most W+1 tasks into the call
        # queue ahead of the W running (`EXTRA_QUEUED_CALLS`), so the file
        # that ended a worker is among the first 2W+1 not returned. An
        # internal detail, and a wrong guess costs time, never a file: a
        # batch that comes back whole goes back to full width, and the
        # next death starts another one-at-a-time round further on.
        alone = min(len(pending), 2 * max(1, strategy.max_workers) + 1)
        logger.warning(
            "An ingest worker process ended (%s), during this call or "
            "before it, with %d file(s) not yet returned; reading the next "
            "%d one at a time on a fresh worker to find any file that ends "
            "it.",
            describe_exception(failure), len(pending), alone)


def _its_key_is_in_use(patient) -> bool:
    """Whether a value has been derived under an ID-less patient's key.

    Re-keying such a patient to a real Patient ID would contradict that
    value, so ingest links a later file carrying the ID under the ID-less
    patient instead (with a `WARNING` row), and the subject exports an
    empty Patient ID. The evidence read, each of which counts alone: any
    PHI status recorded on the patient, a study or an instance (stale or
    current); a study's `date_shifted` or any `_shifted_dates` in an
    instance's item tree; and an instance's `_locked_token`.

    Args:
        patient (Patient): An ID-less patient.

    Returns:
        bool: True when any evidence is found.
    """
    # Three things derive from the key:
    #
    # - A scan result. `audit()` scans the patient under its key and raises
    #   no Patient ID finding for a synthetic key, so its report is settled
    #   against the key: re-keyed in between, the patient would reach
    #   `anonymize(report)` with an ID no finding covers and export it in
    #   the clear. Read from the raw `_phi_status`, not through
    #   `phi_status`: an edit since the scan reads UNSCANNED, but the scan
    #   still ran under the key. A stale status is stored and hydrated
    #   (`phi_status_edited`), so a reopen keeps the refusal. An `audit()`
    #   never saved (`close()` writes no status) leaves nothing to read;
    #   the grade, not this gate, fails that case closed.
    # - A date offset. `date_shifted` is set with the Study Date's shift
    #   record and both are stored; the per-value `_shifted_dates` is
    #   evidence on its own where the status reads UNSCANNED.
    # - An identity token, needed apart from the status:
    #   `lock_identities([patient_id])` locks with no scan and records
    #   none, and stashes the Patient ID the export writes, `''`, so a
    #   restore after a re-key would write `''` over the real ID.
    #   `_locked_token` is this store's own embed; a foreign Encrypted
    #   Attributes Sequence from a source file is not a lock and is not
    #   read.
    def scanned(entity):
        """Whether a scan or a pass recorded a status on `entity`.

        Args:
            entity (TrackedEntity): A patient, study or instance.

        Returns:
            bool: True when its raw `_phi_status` is set and not UNSCANNED.
        """
        return entity._phi_status not in (None, PhiStatus.UNSCANNED)

    if scanned(patient):
        return True
    for study in patient.studies:
        if study.date_shifted or scanned(study):
            return True
        for series in study.series:
            for instance in series.instances:
                if instance._locked_token or scanned(instance):
                    return True
                for item, _path in iter_item_tree(instance):
                    if item._shifted_dates:
                        return True
    return False


class _PatientLink(NamedTuple):
    """Which patient a file links under, decided before the graph changes.

    `_plan_patient_link` decides it by reading only; `_apply_patient_link`
    does it. The split is #995's: everything that can raise is done before
    the first mutation, so a file refused at its link leaves nothing of
    itself in the graph.

    Attributes:
        kind (str): `"held"` (link under `target` as it stands), `"rekey"`
            (re-key the ID-less `owner` to the file's ID), `"merge"` (move
            `owner`'s studies onto `target`, the patient with that ID, and
            remove `owner`), or `"new"` (append the patient the caller
            built).
        owner (Patient): The ID-less patient a `"rekey"` or `"merge"`
            changes; otherwise None.
        target (Patient): The patient the file links under, for every kind
            but `"new"`.
        linked_under_id_less (bool): True when the file carries a Patient
            ID and is linked under an ID-less patient whose key is in use;
            the linkage then owes its `WARNING` row.
    """

    kind: str
    owner: Any
    target: Any
    linked_under_id_less: bool


def _plan_patient_link(patient_map, meta, owner) -> _PatientLink:
    """The patient a file links under, decided by reading only.

    - **No Patient ID:** the owner, or the patient keyed on this study's
      synthetic key, created if need be.
    - **A Patient ID, and the study is held by an ID-less patient** (a
      study whose Patient ID was stripped from some of its files): that
      patient is **re-keyed** to the real ID -- or, when a patient with
      that ID exists, its studies move onto it and the ID-less patient is
      removed. Only while nothing has been derived under the ID-less key
      (`_its_key_is_in_use`); otherwise the file links under the ID-less
      patient and the plan says it owes the `WARNING` row. Neither branch
      creates an empty patient.
    - **A Patient ID, and the study is held**: the holder, as it stands.
      Every holder that does not hold this ID or this store's pseudonym
      of it was declined (#745), so a late series of a study `anonymize()`
      renamed joins the `ANON_` patient and creates no patient (#1072).
    - **Otherwise** (no one holds the study): the patient with the file's
      ID, created if need be.

    Nothing here changes `patient_map`, a patient or the store.

    Args:
        patient_map (dict): Patient ID to `Patient`.
        meta (dict): The file's metadata, with `_linkage_keys`' `pid` and
            `no_patient_id`.
        owner (Patient): The patient already holding the file's study, or
            None.

    Returns:
        _PatientLink: The decision. Its kind is `"new"` exactly when the
        caller must build the patient (`Patient(pid, meta['pname'])`).
    """
    # Two patients sharing a real Study UID never reach here: the later
    # file is declined above the sidecar write (`_held_by_another_patient`,
    # #745).
    pid = meta['pid']
    if meta['no_patient_id']:
        if owner is not None:
            return _PatientLink("held", None, owner, False)
    elif owner is not None and is_synthetic_patient_id(owner.patient_id):
        if _its_key_is_in_use(owner):
            return _PatientLink("held", None, owner, True)
        existing = patient_map.get(pid)
        if existing is None:
            return _PatientLink("rekey", owner, owner, False)
        return _PatientLink("merge", owner, existing, False)
    elif owner is not None:
        # The study's holder is this file's patient: #745 has already
        # declined a file whose Patient ID names another patient
        # (`_held_by_another_patient`), so a holder reaching here holds
        # this ID or this store's pseudonym of it. Falling through to
        # `patient_map.get(pid)` found no patient under the source ID of a
        # study `anonymize()` had renamed, and built one: the file went
        # into the holder's study, and the new patient held nothing
        # (#1072, #1065) -- counted by the report, raised by `audit()`,
        # locked as 0 instances. **The order trap:** `owner` is read
        # through the same `_held_under` key #745's check reads above the
        # sidecar write. Let the two lookups differ (one under the source
        # UID, one under the replacement) and this arm links a file under
        # a holder #745 never compared.
        return _PatientLink("held", None, owner, False)
    pat = patient_map.get(pid)
    if pat is None:
        return _PatientLink("new", None, None, False)
    return _PatientLink("held", None, pat, False)


def _apply_patient_link(store, patient_map, study_owner, plan, pid,
                        new_patient):
    """Do what `_plan_patient_link` decided; the patient the file links under.

    Graph mutation only. It is called once every object and row the file
    owes has been built and queued, so nothing here is expected to raise.

    Args:
        store (DicomStore): The store being populated.
        patient_map (dict): Patient ID to `Patient`, updated in place.
        study_owner (dict): Study UID to owning `Patient`, updated in
            place when studies move.
        plan (_PatientLink): The decision.
        pid (str): The file's Patient ID (`meta['pid']`).
        new_patient (Patient): The patient the caller built for a `"new"`
            plan; None otherwise.

    Returns:
        Patient: The patient the file links under.
    """
    # The studies move is what `SqliteStore._reparent_studies` persists.
    if plan.kind == "new":
        store.patients.append(new_patient)
        patient_map[pid] = new_patient
        return new_patient
    if plan.kind in ("rekey", "merge"):
        owner = plan.owner
        patient_map.pop(owner.patient_id, None)
        if plan.kind == "rekey":
            owner.patient_id = pid
            owner.mark_modified()
            patient_map[pid] = owner
            return owner
        moved = list(owner.studies)
        plan.target.studies.extend(moved)
        for moved_study in moved:
            study_owner[moved_study.study_instance_uid] = plan.target
        owner.studies.clear()
        store.patients.remove(owner)
    return plan.target


def _linkage_rows(uid, meta, linked_under_id_less) -> List[Dict[str, Any]]:
    """The `WARNING` rows a linkage owes, one per fact, naming the
    instance and never a value.

    One row per UID the source lacked (a generated Study or Series
    Instance UID grades the run: a Type 1 element is written with a value
    the source never held), and one when the file was linked under an
    ID-less patient. An absent or empty Patient ID writes no row: it is
    Type 2, and empty is legal.

    Built, not written: `import_files` queues them with the file's other
    rows just before the link (#997).

    Args:
        uid (str): The instance's SOP Instance UID.
        meta (dict): The file's metadata, with `_linkage_keys`'
            `generated_study` and `generated_series`.
        linked_under_id_less (bool): `_PatientLink.linked_under_id_less`.

    Returns:
        list: `log_audit` keyword arguments, one dict per row.
    """
    rows = []
    for key, element in (('generated_study', "Study Instance UID"),
                         ('generated_series', "Series Instance UID")):
        if meta.get(key):
            rows.append(dict(
                action_type="WARNING", entity_uid=uid,
                details=(f"{element} absent from the source of instance "
                         f"{uid}; the export writes a UID generated for it.")))
    if linked_under_id_less:
        rows.append(dict(
            action_type="WARNING", entity_uid=uid,
            details=(f"Instance {uid} carries a Patient ID, and its study "
                     "belongs to a patient whose files carried none, under "
                     "whose key a date was already shifted or an identity "
                     "locked; it was linked under that patient, which exports "
                     "an empty Patient ID, because re-keying would contradict "
                     "them.")))
    return rows


def _held_under(held, uid, secret, roots=(None,)):
    """The key `held` files `uid`'s entity under.

    A Study or Series `anonymize()` renamed is keyed on its replacement,
    and a later file of it carries the source UID, so the file joins the
    renamed entity rather than creating a second one.

    Args:
        held: The keys already held (a mapping or set).
        uid (str): The UID the file carries.
        secret: The project secret, or falsy when there is none.
        roots: The roots to try (#858): the configuration's `uid_root`,
            None for `2.25.`, and every root the store already minted
            under (`privacy._minted_roots`).

    Returns:
        str: `uid` itself when held; its first replacement under `secret`
        and one of `roots` that is held; otherwise `uid`, so a new entity
        is created under the UID the file carries.
    """
    # Without this the file would make a second Study under the source UID,
    # and the next `anonymize()` would give it the first's UID, which the
    # store's UNIQUE key refuses. The patient key of an ID-less subject
    # embeds the source Study UID and is never rewritten
    # (`NO_PATIENT_ID_PREFIX`), so it is found by the file's own UID.
    if uid in held or not secret:
        return uid
    #
    # Every root, not only the one in force (owner ruling R2 on X13a): a
    # study renamed under one root and joined by a file ingested after the
    # configuration named another would otherwise split in two.
    from .privacy import _replacement_uids_for  # pylint: disable=import-outside-toplevel
    for replaced in _replacement_uids_for(uid, secret, roots):
        if replaced in held:
            return replaced
    return uid


def _held_by_another_patient(owner, meta, secret) -> bool:
    """Whether a file's study is held by a patient the file does not name.

    True only when the file carries a real Patient ID, the study's owner
    holds a real one too, and the two do not name one patient. One
    patient's two spellings are the original ID and the pseudonym this
    store gives it, read under the owner's jitter scheme
    (`canonical_patient_key`, the key the date shift and the remediation
    holder check already use), so a file of a study `anonymize()` renamed,
    carrying its patient's original ID, is that patient's. An ID-less file
    or an ID-less owner is `_plan_patient_link`'s case (#584), never this one.

    Args:
        owner (Patient): The patient holding the file's study, or None.
        meta (dict): The file's metadata, with `_linkage_keys`' `pid` and
            `no_patient_id`.
        secret: The project secret, or falsy when the store holds none.

    Returns:
        bool: True when the file must be declined (#745).
    """
    if owner is None or meta['no_patient_id']:
        return False
    if is_synthetic_patient_id(owner.patient_id):
        return False
    pid = meta['pid']
    if owner.patient_id == pid:
        return False
    from .entities import JITTER_SCHEME_UNKEYED  # pylint: disable=import-outside-toplevel
    from .privacy import canonical_patient_key  # pylint: disable=import-outside-toplevel
    scheme = owner._jitter_scheme
    # No secret: this store has replaced no keyed ID, so a keyed owner
    # holding another ID is another patient.
    if not secret and scheme != JITTER_SCHEME_UNKEYED:
        return True
    return (canonical_patient_key(pid, secret, scheme)
            != canonical_patient_key(owner.patient_id, secret, scheme))


def _linkage_keys(ds) -> dict:
    """The keys ingest links a file by: its patient, study and series.

    - **study**: the Study Instance UID if non-blank; otherwise a UID
      generated from the Series Instance UID, or the SOP Instance UID when
      that is blank too -- one generated study per source series, or per
      file. Never from the Patient ID.
    - **series**: the Series Instance UID if non-blank; otherwise a UID
      generated from the study's, so never shared across studies.
    - **pid**: the Patient ID if it holds anything but whitespace;
      otherwise `NO_PATIENT_ID_PREFIX + study`.

    Args:
        ds: The pydicom `Dataset` being ingested.

    Returns:
        dict: `pid`, `sid`, `ser_id`, `no_patient_id`, and
        `generated_study` / `generated_series`, which say which UIDs the
        source did not carry (the parent writes one `WARNING` row per
        generated UID).
    """
    # No placeholder key: ingest's patient, study and series maps are
    # global, so a shared placeholder would merge unrelated subjects into
    # one patient and link a second patient's UID-less file under the
    # first patient's study. Never from the Patient ID: an unkeyed hash of
    # an MRN in an exported UID lets anyone confirm a guessed MRN. The
    # file's own data says nothing finer than "the patient of this study"
    # for a missing Patient ID (PatientName is commonly absent too).
    def usable(keyword):
        """The element's value, or None when absent or blank.

        Args:
            keyword (str): A pydicom keyword.

        Returns:
            Optional[str]: The stripped string (the Patient ID
            unstripped), or None.
        """
        value = ds.get(keyword)
        if value is None or not str(value).strip():
            return None
        return str(value).strip() if keyword != "PatientID" else value

    sop = ds.get("SOPInstanceUID", None)
    study = usable("StudyInstanceUID")
    series_uid = usable("SeriesInstanceUID")
    generated_study = study is None
    if generated_study:
        study = generated_uid("study", series_uid or str(sop))
    generated_series = series_uid is None
    if generated_series:
        series_uid = generated_uid("series", study)
    pid = usable("PatientID")
    no_patient_id = pid is None
    if no_patient_id:
        pid = NO_PATIENT_ID_PREFIX + study
    return {'pid': pid, 'sid': study, 'ser_id': series_uid,
            'no_patient_id': no_patient_id,
            'generated_study': generated_study,
            'generated_series': generated_series}


#: The range an IS value can hold (PS3.5 Table 6.2-1).
_IS_MIN, _IS_MAX = -(2 ** 31), 2 ** 31 - 1


def _instance_number_of(ds) -> int:
    """The file's Instance Number (0020,0013) as an int, or 0 (#810).

    Read for `Instance.instance_number`, which the WFDB record name, the
    store's `instance_number` column and the scan worker's clone take. The
    attribute `0020,0013` is populated from the element separately and is
    not touched by this.

    A value pydicom does not read as a single integer -- absent, empty,
    multi-valued, a fraction (pydicom reads `4.5` as `ISfloat`), or text it
    cannot convert, which it leaves as a `str` -- reads as 0, the value a
    file with no Instance Number gets, and so does an integer outside IS's
    range. An ill-formed Instance Number is not a reason to refuse the
    file, and that includes an infinite value (`inf`, `-inf`, `1e400`),
    whose read makes pydicom raise `OverflowError` even in its default
    reading mode: it reads as 0 too (#870), and `_read_element` holds the
    element as the file's text for the export to drop with its row.
    Until #870 that `OverflowError` refused the file.
    What pydicom does read as one integer is taken as it reads it,
    including spellings a conformant IS string would not use: `1e3` and
    `1_000` read as 1000, `4.0` as 4. The range check is also what keeps a
    long malformed value out of the store's INTEGER column, which would
    overflow on save.

    Args:
        ds: The pydicom Dataset read from the file.

    Returns:
        int: A plain `int`, never pydicom's `IS`, so the field pickles and
        binds to sqlite as the builtin.
    """
    # `IS` is an `int` subclass. A `MultiValue`, an `ISfloat`, None and the
    # `str` pydicom leaves unconverted are not, and read as 0. No `str`
    # arm: pydicom leaves text unconverted only when `float()` refused it,
    # and `int()` refuses everything `float()` does. `OverflowError` only:
    # `populate_attrs` (through `_read_element`) takes the same element
    # without raising, so catching it here is what lets the file in. Any
    # other exception -- an invalid value under pydicom's RAISE mode --
    # `populate_attrs` raises on the same element, and the file is refused
    # either way; a wider `except` here would not keep it.
    try:
        value = ds.get("InstanceNumber")
    except OverflowError:
        return 0
    if not isinstance(value, int):
        return 0
    number = int(value)
    return number if _IS_MIN <= number <= _IS_MAX else 0


def _series_number_of(ds):
    """The file's Series Number (0020,0011) as pydicom reads it, or 0.

    0 when the file has none, as before, and when pydicom's read raises
    `OverflowError` for an infinite value (#870), which refused the file.
    `populate_attrs` holds the element itself (`_read_element`), and the
    export drops it with a `DATA_LOSS` row. 0 too when the element holds
    several values (#985). Every other value is returned as pydicom reads
    it, unchanged by #870.

    Args:
        ds: The pydicom Dataset read from the file.

    Returns:
        The value for `Series.series_number`.
    """
    try:
        value = ds.get("SeriesNumber", 0)
    except OverflowError:
        return 0
    # Two numbers are not a number, and the column holds one. Handed on as
    # pydicom's `MultiValue`, the value made the save that ends `ingest()`
    # raise `sqlite3.ProgrammingError` and the folder was not stored (#985).
    # 0, as for the unreadable value above, and never a join: the field is
    # the store's number for the series and names no file (#869). The
    # file's own element is held by `populate_attrs` with both values.
    if isinstance(value, MultiValue):
        return 0
    return value


#: The three Pixel Data elements a frame count divides (PS3.3 C.7.6.3).
_FRAMED_PIXEL_TAGS = (0x7FE00008, 0x7FE00009, 0x7FE00010)


def _refuse_an_infinite_frame_count(ds) -> None:
    """Refuse an image whose NumberOfFrames reads as infinite, by name (#870).

    Every other IS element that reads as infinite is held as its text and
    dropped at export with a row (`_read_element`). NumberOfFrames over
    Pixel Data cannot be: the count is what divides the pixels into
    frames, and every decode -- pydicom's and ours -- converts it to an
    integer first. So the file is refused, as before #870, but with a
    reason that names the element; pydicom's own was `OverflowError:
    cannot convert float infinity to integer`, naming nothing (review
    of #900, F3). A file with no Pixel Data is not refused: the count lays
    nothing out there.

    Until 1.1 the sentence quoted the file's text (`('inf')`) and ended in
    CPython's `(caused by OverflowError: cannot convert float infinity to
    integer)`. Both are gone (owner ruling 2026-11-25, X8-Q3, #1056): no
    refusal of this library's quotes a file's bytes (#747, #1022, #1097),
    and the tail was the interpreter's words, not ours.

    Raises:
        ValueError: The image's NumberOfFrames reads as infinite.
    """
    if not any(tag in ds for tag in _FRAMED_PIXEL_TAGS):
        return
    try:
        ds.get("NumberOfFrames")
    except OverflowError:
        # `from None`: a cause would be appended to the row by
        # `describe_exception`, in CPython's words.
        raise ValueError(
            "NumberOfFrames (0028,0008) reads as infinite; the frame count "
            "divides Pixel Data into frames, so the image cannot be read "
            "without a finite one") from None


#: The pixel-description elements read before any pixel is, each of which
#: takes one value, in the order a file holding two of them is named by
#: (#942). The keyword, and the name the refusal spells it by: the form
#: every group 0028 sentence of this library uses. HighBit and Planar
#: Configuration are not here: a file with two values in either is
#: ingested, and adding them would refuse files that ingest today.
#: Samples per Pixel and Pixel Representation are not here either: pydicom
#: refuses two values in each in its own sentence naming the element,
#: which is kept (the 2026-10-11 ruling).
_PIXEL_DESCRIPTION_NAMES = (
    ("PhotometricInterpretation", "PhotometricInterpretation (0028,0004)"),
    ("NumberOfFrames", "NumberOfFrames (0028,0008)"),
    ("Rows", "Rows (0028,0010)"),
    ("Columns", "Columns (0028,0011)"),
    ("BitsAllocated", "BitsAllocated (0028,0100)"),
    ("BitsStored", "BitsStored (0028,0101)"),
)


def _int_reads(text: str) -> bool:
    """Whether pydicom's `int()` of a frame count held as `text` succeeds.

    The same call pydicom makes (`int(nr_frames) if isinstance(nr_frames,
    str)`, `pixels.utils`), so Rule B refuses exactly the texts pydicom
    refused and no other. Do not replace it with a pattern of digits: a
    count stated under a text VR (`' 1 '`, `'+1'`) reads under `int()` and
    was ingested, and a stricter test refuses it (review of X8a, round 1).
    This is `int()` of a `str` only, never of the element: a zero-length
    IS count is None and never reaches here.
    """
    try:
        int(text)
    except ValueError:
        return False
    return True


def _refuse_a_pixel_description_that_does_not_read(ds) -> None:
    """Refuse an image whose pixel description pydicom reads in CPython's words.

    Two rules, both only for a file holding Pixel Data (`_FRAMED_PIXEL_TAGS`):
    a file without it is ingested whatever these elements hold.

    **Rule B, a frame count that is not a number (#1056).** NumberOfFrames
    that pydicom hands over as a `str` -- an IS it could not convert (`1A`,
    `nan`, or `''` from a value of spaces), or any value stated under a
    text VR such as LO -- is converted by pydicom with Python's `int()`.
    Where that `int()` fails, the file was refused quoting its value; it
    is refused here unasked: pydicom's answer is a `ValueError`, the class
    of its own sentences, and only the message text could tell them
    apart. Where it succeeds (`'1'`, `' 1 '` or `'+1'` under LO), the file
    is not this rule's and reads as it did (X8-Q2: only the wording
    changes). An absent or zero-length IS count (read as 1), `0` and a
    negative count are not this rule's either.

    **Rule A, two values (#942).** When one of `_PIXEL_DESCRIPTION_NAMES`
    holds more than one value, pydicom's own reader is asked first
    (`imagecodecs_handler._header_refusal`). Only when it answers with a
    `TypeError`, which is CPython's words (two values compared or
    hashed), is the first such element named here. Where it answers in
    its own sentence, or could not be asked, this returns and the decode
    says what it says today.

    Both are exceptions to the 2026-10-11 ruling that a refusal made
    before the decode yields to pydicom's, by owner ruling of 2026-11-25
    (X8-Q1, X8-Q2). Neither sentence quotes a value.

    Raises:
        ValueError: Naming the element; never its value.
    """
    if not any(tag in ds for tag in _FRAMED_PIXEL_TAGS):
        return
    # Rule B first, so a file holding both faults gets its sentence. Read
    # with `ds.get`, never `int()` of the element: a zero-length count is
    # None and read as 1 (`declared_frame_count`). Not guarded: the one
    # read that raises, an infinite count's `OverflowError`, is
    # `_refuse_an_infinite_frame_count`'s, which runs first under the same
    # gate and names it. Run before it, this read would turn #870's
    # sentence back into CPython's `OverflowError` (T1d pins the order).
    frames = ds.get("NumberOfFrames")
    if isinstance(frames, str) and not _int_reads(frames):
        raise ValueError(
            "NumberOfFrames (0028,0008) does not hold a whole number; the "
            "frame count divides Pixel Data into frames, so the image "
            "cannot be read without one.")
    # `VM` and not `isinstance(..., MultiValue)`: pydicom hands two US
    # values over as a plain `list`. pydicom is asked only when an
    # element holds two values, so an ordinary file costs nothing and
    # draws no warning from its runner.
    held = []
    for keyword, name in _PIXEL_DESCRIPTION_NAMES:
        try:
            if keyword in ds and ds[keyword].VM > 1:
                held.append((name, ds[keyword].VM))
        except Exception:  # pylint: disable=broad-except
            return
    if not held:
        return
    # By class, never by text: a `TypeError` is CPython's, a `ValueError`
    # or `AttributeError` is pydicom's own sentence naming an element
    # (measured on native, RLE, JPEG 2000 and JPEG-LS sources). A runner
    # that cannot be asked, or that refuses the transfer syntax itself,
    # answers something else, and the decode speaks as before.
    verdict, exc = _header_refusal(ds)
    if verdict != HEADER_REFUSED or not isinstance(exc, TypeError):
        return
    name, count = held[0]
    raise ValueError(
        f"{name} holds {count} values and takes one; the image's pixels "
        f"are read by it, and none is chosen for it.")


#: The four elements ingest links a file by, each of which takes one value.
_LINKAGE_KEY_NAMES = (
    ("SOPInstanceUID", "SOP Instance UID (0008,0018)"),
    ("StudyInstanceUID", "Study Instance UID (0020,000D)"),
    ("SeriesInstanceUID", "Series Instance UID (0020,000E)"),
    ("PatientID", "Patient ID (0010,0020)"),
)


def _refuse_pixels_held_elsewhere(ds) -> None:
    """Refuse an image whose pixels are held elsewhere (#1097).

    A file with no pixel element (`entities._holds_a_pixel_element`) that
    names a Pixel Data Provider URL at the top level or is under a JPIP
    Referenced syntax (`entities._pixels_are_elsewhere`) holds an image
    this library never sees. Ingested, it was exported with the URL as it
    stood under PASS (the source UIDs a JPIP URL's query carries left
    inside it, and no redaction zone reached the pixels it names), or,
    under JPIP Referenced, failed every export. Owner ruling 2026-11-22,
    Q13a.

    Raises:
        ValueError: `entities.pixels_elsewhere_words`, which never quotes
            the URL.
    """
    if _holds_a_pixel_element(ds) or not _pixels_are_elsewhere(ds):
        return
    meta = getattr(ds, "file_meta", None) or {}
    raise ValueError(pixels_elsewhere_words(
        has_url=0x00287FE0 in ds, syntax=meta.get("TransferSyntaxUID")))


def _refuse_a_multi_valued_key(ds) -> None:
    """Refuse a file one of whose linkage keys holds several values (#747).

    A value holding a backslash is read by pydicom as a `MultiValue`.
    Until #747 a multi-valued Patient ID or SOP Instance UID reached the parent's
    maps as an unhashable key and was refused as `Linkage Failed: TypeError:
    unhashable type: 'MultiValue'`, after its frame had been appended to
    the sidecar; a multi-valued Study or Series Instance UID was linked
    under `str()` of the list and exported as `['1.2.3', '1.2.4']`.

    Raises:
        ValueError: Naming the element and how many values it holds.
    """
    # Never a value in the message: a Patient ID is the identifier, and
    # the row this becomes is kept. Never joined into one string: #584's
    # synthetic key starts with a backslash because no single-valued
    # Patient ID read from a file can hold one, and a joined `A\B` would
    # be exactly that. All blanks is refused too -- two blank values are
    # two values, not "no Patient ID".
    #
    # The words are this function's and not an interpreter's: CPython
    # reworded the `TypeError` this replaces between 3.12 and 3.14, and a
    # row that quotes it is two recordings of one run.
    for keyword, name in _LINKAGE_KEY_NAMES:
        value = ds.get(keyword)
        if isinstance(value, MultiValue):
            raise ValueError(
                f"{name} holds {len(value)} values and takes one; the file "
                f"is linked by it, and none is chosen for it.")


#: The VRs pydicom reads as a `str` (PS3.5 6.2), which is what a linkage
#: key is held as. Not `PN` (a `PersonName`), and not `DS` or `IS`: pydicom
#: reads those as numbers, and hands the text over as a `str` only when it
#: cannot convert it. Not the exporter's `_TEXT_VRS`, which answers
#: another question (what the text gate writes) and holds `PN`.
_VRS_READ_AS_STR = frozenset({
    "AE", "AS", "CS", "DA", "DT", "LO", "LT", "SH", "ST", "TM", "UC", "UI",
    "UR", "UT"})


#: pydicom reads a `UN` of a tag it knows under the dictionary's VR only
#: while the value is shorter than this (`pydicom.hooks.raw_element_vr`:
#: `len(raw.value) < 0xFFFF`); at or past it the value stays `bytes`.
_UN_READ_AS_KNOWN_BELOW = 0xFFFF


def _states_no_vr(raw) -> bool:
    """Whether a raw element is the file declining to state a VR.

    Args:
        raw: The element as read, before any conversion.

    Returns:
        bool: True for a VR of None (an Implicit VR file) and for `UN`
        while pydicom will read this `UN` under the dictionary's VR.
    """
    # `UN` is "unknown", not a claim about the value: three files of
    # pydicom's own corpus state it for all four linkage keys
    # (`rtdose_rle.dcm`, `rtdose_rle_1frame.dcm`, `explicit_VR-UN.dcm`),
    # and pydicom reads each under the dictionary's `UI` and `LO`, as it
    # does an Implicit VR file. The fingerprint found this: the rule as
    # first written refused all three. With
    # `pydicom.config.replace_un_with_known_vr` switched off pydicom hands
    # such a key over as `bytes`, and `UN` is then refused like `OB`.
    #
    # So is a `UN` of 65,535 bytes or more, which pydicom leaves as `bytes`
    # with the switch on (owner ruling on #1046, 2026-10-10). Decided by
    # what pydicom will do, from the length the file states, never by
    # converting the value to see. An element with no stated length here
    # is not a raw one, and is not vouched for.
    vr = raw.VR
    if vr is None:
        return True
    return (vr == "UN" and bool(pydicom.config.replace_un_with_known_vr)
            and getattr(raw, "length", _UN_READ_AS_KNOWN_BELOW)
            < _UN_READ_AS_KNOWN_BELOW)


def _vr_as_stated(vr) -> str:
    """The words the refusal uses for the VR a file states.

    Args:
        vr: The two characters the file holds where a VR goes.

    Returns:
        str: `as XX` for two upper-case ASCII letters, and otherwise a
        phrase that quotes nothing.
    """
    # pydicom takes any two bytes from `AA` to `ZZ` as an explicit VR, so
    # the second is the file's to choose: `Z\n` put a newline in
    # `IngestSummary.failures`. A row never carries bytes of the file that
    # nothing has judged. Two upper-case letters is the shape of every VR
    # PS3.5 defines, and of `ZZ`, which is named because it can be.
    text = str(vr)
    if len(text) == 2 and text.isascii() and text.isalpha() and text.isupper():
        return f"as {text}"
    return "under a VR the standard does not define"


def _refuse_a_key_that_is_not_text(ds) -> None:
    """Refuse a file that states a VR that is not text for a linkage key (#1022).

    An Explicit VR file states a VR for each element, and nothing makes it
    state the dictionary's. pydicom reads `(0008,0018)` written `OB` as
    `bytes`, `US` as an `int`, `PN` as a `PersonName`, `SQ` as a
    `Sequence`. Until #1022 a SOP Instance UID or Patient ID held that way
    reached the save that ends `ingest()`, which refused the whole graph
    (#721, #949), so one file cost the folder; a Study or Series Instance
    UID was linked under `str()` of the value (``"b'1.2.3.4\\x00'"``, `'7'`,
    `'[]'`) with no row; an `SQ` was refused in the interpreter's words,
    which differ between 3.12 and 3.14t.

    Raises:
        ValueError: Naming the element and the VR the file states for it.
    """
    # The VR and not the value, for two reasons. A DS or IS whose text
    # pydicom cannot convert (`abc`, `1.2.3.4`) is handed over as a `str`,
    # so "is the value a `str`" would ingest `DS '1.2.3.4'` and refuse
    # `DS '1.5'`. And reading the value converts it, which raises for some
    # (`IS '1e400'`: `OverflowError`), in words that are pydicom's. The
    # raw element's VR is the file's own statement. `keep_deferred=True`
    # is what makes the read convert nothing: without it pydicom converts
    # a zero-length element on the spot (#740's trap), and an empty key
    # stated `ZZ` was refused as `NotImplementedError: Unknown Value
    # Representation`. One shape is converted before anyone asks: a `UN`
    # of undefined length is read by pydicom as a sequence while the file
    # is parsed, so its VR here is `SQ` and it is refused as one.
    #
    # `pydicom.config.datetime_conversion` is the other switch of the
    # `UN` one's kind, and the rule does not read it. Switched on in the
    # process that reads the file, pydicom hands every `DA`, `DT` and `TM`
    # value over as a date or time object: a key stated `DA` (which this
    # rule takes as text) and every date and time in the graph. Measured
    # (#1051): the private bare importer run in threads (3.14t, or
    # `ISOCENTER_FORCE_THREADS=1` on 3.12) then holds pydicom's objects.
    # `Session.ingest()` reads in its own spawned processes, which a
    # switch set in the caller's process does not reach, so it holds `str`
    # on every build. Nothing in the library sets the switch. Left as
    # documented by owner ruling 2026-11-25 (X8-Q10);
    # `test_a_session_ingest_holds_text_keys_under_datetime_conversion`
    # fails the day `Session.ingest()` reads where the switch reaches.
    #
    # A file that states no VR for the key (`_states_no_vr`) is read under
    # the dictionary's `UI` and `LO`, and is not this rule's.
    #
    # Never a value in the message, as for #747's refusal above, and never
    # the name of the Python type pydicom chose: that is pydicom's, and
    # the VR is the file's. An empty element is refused like a full one:
    # the rule is one sentence about the file, with no second question.
    for keyword, name in _LINKAGE_KEY_NAMES:
        if keyword not in ds:
            continue
        raw = ds.get_item(keyword, keep_deferred=True)
        if not _states_no_vr(raw) and raw.VR not in _VRS_READ_AS_STR:
            raise ValueError(
                f"{name} is written {_vr_as_stated(raw.VR)}, not as text; "
                f"the file is linked by it, and no text is chosen for it.")


def ingest_worker(fp: str) -> Tuple:
    """
    Worker function to read DICOM and construct Instance object.

    Designed for parallel execution. Reads a file, extracts metadata, constructs
    an Instance object, and optionally extracts raw pixel data and raw waveform
    data for eager sidecar loading. Never raises: every failure, including
    a result that cannot be pickled, comes back as the error string.

    Args:
        fp (str): File path to read.

    Returns:
        tuple: (metadata_dict, instance_object, pixel_bytes, pixel_hash,
        pixel_alg, waveform_bytes, waveform_hash, error_string). On
        failure the first slot is `{'path': fp}`, the next six are None
        and the last is the reason; on success the reason is None.
    """
    # pylint: disable=missing-raises-doc
    # The ValueError raised below is caught by this function's own
    # blanket `except` and returned as the error string.
    try:
        # Eager load (read pixels)
        ds = pydicom.dcmread(fp, stop_before_pixels=False, force=True)

        # Before anything reads a linkage key: `meta` below converts the
        # SOP Instance UID, and a value pydicom cannot convert would be
        # refused in pydicom's words. Here, in the worker, so the parent
        # never appends this file's frame to the sidecar (#1022).
        _refuse_a_key_that_is_not_text(ds)

        # Determine SOP Class UID with fallback to File Meta.
        # `_source_text` inside `str()`, on both reads: an element holding
        # two values is a `MultiValue`, and `str()` of that is the text of
        # a Python list, which the field, the store's column and the scan
        # clone then held (#998). Joined, not refused (owner ruling Q6 A):
        # nothing is linked by the SOP class. With `(0008,0016)` in the
        # dataset no exported byte follows the field: the element is
        # written from the instance's own, which `populate_attrs` holds
        # with both values, and pydicom's writer copies that into
        # `(0002,0002)`. On the fallback read below the instance has no
        # element of its own, so the field IS what `(0008,0016)` and
        # `(0002,0002)` are exported from: the list's text went out as one
        # value there, and the joined text goes out as the source's two
        # (review of #1046). The validator reads the field through the
        # file meta, and takes two classes as a class it does not know
        # (`IODValidator._modules_for`).
        sop_class = str(_source_text(ds.get("SOPClassUID", "")))
        if not sop_class and "MediaStorageSOPClassUID" in ds.file_meta:
            sop_class = str(_source_text(ds.file_meta.MediaStorageSOPClassUID))

        # Extract Linking Metadata
        meta = {
            # Absent becomes empty, never a placeholder (#746). A placeholder
            # cannot be told from a recorded name downstream: the export
            # stamped `Unknown` from the Patient beside `(0012,0062) YES`,
            # and the scan had to exempt the literal by name, so a file
            # really carrying `Unknown` kept it. Empty is what Type 2
            # "unknown" is, and what #584 does for a Patient ID.
            # `_pn_text`, never `str()`: a name holding two values is a
            # `MultiValue`, whose `str()` is the text of a Python list (#937).
            'pname': _pn_text(ds.PatientName) if "PatientName" in ds else "",
            # Absent stays absent. A placeholder date cannot be told from a
            # real one downstream: SHIFT_DATE would jitter it and export
            # it as genuine study timing.
            'sdate': str(ds.StudyDate) if "StudyDate" in ds else None,
            # `_source_text` on the four text fields of the `series` row:
            # an element holding two values is a `MultiValue`, which the
            # store cannot bind (#985).
            'modality': _source_text(ds.get("Modality", "OT")),
            'sop': ds.get("SOPInstanceUID", None),
            'sop_class': sop_class,
            'man': _source_text(ds.get("Manufacturer", "")),
            'model': _source_text(ds.get("ManufacturerModelName", "")),
            'dev_sn': _source_text(ds.get("DeviceSerialNumber", "")),
            'series_num': _series_number_of(ds),
        }

        if not meta['sop']:
            raise ValueError("Missing SOPInstanceUID. Likely not a valid DICOM file.")
        # Here, in the worker, so the parent never appends this file's
        # frame to the sidecar; and before `_linkage_keys`, which would
        # hand the parent an unhashable Patient ID or a list's text.
        _refuse_a_multi_valued_key(ds)
        _refuse_an_infinite_frame_count(ds)
        # After #870's, which names an infinite count: run first, this
        # one's read of NumberOfFrames raises CPython's `OverflowError`
        # for it. Before every decode-side refusal (#942, #1056).
        _refuse_a_pixel_description_that_does_not_read(ds)
        # After the linkage-key refusals, so their rows speak first for a
        # file both would refuse (#1097). Asked of the dataset alone, by
        # presence: the read door's own two facts.
        _refuse_pixels_held_elsewhere(ds)
        # After the SOP check: a generated study falls back to the SOP UID.
        meta.update(_linkage_keys(ds))

        # Construct Instance (Metadata Only)
        # The file's Instance Number, not 0 (#810). `__post_init__` sets
        # `0020,0013` from it, and `populate_attrs` below then writes the
        # file's own element over that whenever the file has one.
        inst = Instance(meta['sop'], meta['sop_class'],
                        _instance_number_of(ds), file_path=fp)
        # And when the file has none, the attribute goes: the 0 that
        # `__post_init__` wrote is ours, not the file's, and was exported
        # as `(0020,0013) '0'` (#870). The field keeps its 0, for the
        # store column, the scan clone and the WFDB record name, which
        # reads the attribute and spells an absent one "0" anyway. `in`
        # does not convert the value, so it cannot raise for an infinite
        # one; a zero-length element is present and is kept. Both
        # hydration sites in `persistence.py` repeat this for a reopen.
        if "InstanceNumber" not in ds:
            del inst.attributes["0020,0013"]
        # Losses ride `meta` rather than a ninth tuple slot, as the
        # multiplex-group loss does. This worker may be in a subprocess
        # with no store handle, so the loss travels and the parent
        # records it.
        dropped = []
        unscanned = []
        nested = []
        unconverted = []
        # #700's values ride `meta` like the other collectors: ints and
        # tuples only, so they pickle from a spawned worker.
        ambiguous = []
        populate_attrs(ds, inst, dropped, unscanned=unscanned, nested=nested,
                       unconverted=unconverted, ambiguous=ambiguous)
        meta['big_endian_unconverted'] = unconverted
        meta['ambiguous_unsigned'] = ambiguous
        # Between the walk and `meta['dropped_private_binary']`, so the
        # candidates that failed to decode land in `dropped` before it is
        # handed over. `_decode_nested_pixels` appends them itself: it is
        # the code that knows.
        nested_offset_tables = []
        nested_high_bits = []
        nested_precisions = []
        nested_beyond = []
        meta['nested_pixels'] = _decode_nested_pixels(
            ds, nested, dropped, inst, offset_tables=nested_offset_tables,
            high_bits=nested_high_bits, precisions=nested_precisions,
            beyond_precisions=nested_beyond)
        meta['nested_offset_table'] = nested_offset_tables
        # Ints, bools, strs and None only, so it pickles from a spawned
        # worker like the rest of `meta`.
        meta['nested_high_bit'] = nested_high_bits
        meta['nested_precision'] = nested_precisions
        meta['nested_beyond_precision'] = nested_beyond
        meta['dropped_private_binary'] = dropped
        # Rides `meta` for the same reason as `dropped_private_binary`
        # above: this worker may be in a subprocess with no store
        # handle, and the return arity is unpacked at every call site.
        meta['unscanned_private_sequences'] = unscanned

        # Isocenter internally manages pixels as standard contiguous arrays (Interleaved)
        # So we MUST ensure PlanarConfiguration=0 in metadata to match our converted data
        if inst.attributes.get("0028,0006") == 1:
            inst.set_attr("0028,0006", 0)
        # A colour image with no Planar Configuration, or an empty one, is
        # read as 0 (#1134): the graph holds 0, which describes the stored
        # interleaved bytes (and so `redact()`'s `set_pixel_data()` writes
        # no descriptor), and the key records that the 0 was inferred, for
        # the export's note and the report's count. Asked here, before the
        # decode below supplies the element on `ds`. Disjoint from the
        # rewrite above: a declared 1 is not inferred.
        planar_inferred = _planar_configuration_to_infer(ds)
        if planar_inferred is not None:
            inst.set_attr("0028,0006", 0)
            # Directly, never through `set_attr`, which lower-cases a key;
            # it rides the save `set_attr` just made due.
            inst.attributes[PLANAR_INFERRED_ATTR] = planar_inferred
        # A declared value other than 0 under a syntax whose stream fixes
        # the layout is read as 0 (#1137): the graph holds 0 (load-bearing
        # for a declared 2, which the rewrite above does not touch), and
        # the key records the override, for the export's note and the
        # report's count. Asked before the decode, which writes the
        # element on `ds`. Disjoint from the inference just above.
        planar_overridden = _planar_configuration_to_override(ds)
        if planar_overridden is not None:
            inst.set_attr("0028,0006", 0)
            inst.attributes[PLANAR_OVERRIDDEN_ATTR] = planar_overridden

        # Extract & Process Pixel Data
        p_bytes = None
        p_hash = None
        p_alg = None

        if "PixelData" in ds:
            # The offset table against NumberOfFrames, before the decode.
            # Asked here, not left to the decoder: pydicom returns every
            # frame the table names -- and, with no table, every frame its
            # walk of the fragments finds, or every whole frame a native
            # element's length holds -- so an excess would be stored whole
            # under a header that declares fewer, accepted with no row, and
            # refused later by the loader with an Integrity Error against
            # the wrong cause.
            #
            # Excess: keep the declared frames. NumberOfFrames is the
            # dataset's declared shape, and frames beyond it are not
            # addressable by any conformant reader of this object;
            # refusing would throw away a readable image. What was dropped
            # rides `meta`, like `waveform_groups` below, because this may
            # be a subprocess with no store handle -- `import_files`
            # writes the DATA_LOSS row.
            #
            # Fewer frames than declared: refused, with a reason naming
            # both counts. There is no frame to keep for the ones the
            # table does not name, and the decoder's own refusal would be
            # pydicom's message-less StopIteration -- an ERROR row reading
            # `Decompression Failed: ` and nothing else.
            decode_kwargs = {}
            counted = offset_table_frame_count(ds)
            if counted is not None and counted[0] != counted[1]:
                if counted[0] < counted[1]:
                    return ({'path': fp}, None, None, None, None, None, None,
                            frame_count_mismatch_words(counted))
                decode_kwargs['allow_excess_frames'] = False
                # An RLE buffer counted fragment by fragment has to be
                # decoded by that count too, or pydicom joins the
                # fragments again and `allow_excess_frames` truncates
                # nothing. One counter feeds both, so the frames
                # decoded and the frames this row names are one number.
                # Whole codestreams under one declared frame too (#1088).
                if read_one_per_fragment(counted[3]):
                    decode_kwargs['number_of_frames'] = counted[0]
                meta['offset_table_excess'] = counted
            else:
                # Bytes beyond the declared frames that are not a whole
                # frame (#1090): the decode drops them and the export has
                # no place for them. Only where no excess was counted, so
                # one file never gets both rows.
                trailing = native_trailing_words(ds)
                if trailing is not None:
                    meta['native_trailing'] = trailing
            # Asked of the header before the decode, so both decoders'
            # files get it; attached only once the decode succeeds.
            high_bit_mismatch = _high_bit_mismatch(ds)
            # LossyImageCompression the same way: asked of the header and
            # frame 0 before the decode, recorded only once it succeeds.
            # Top level only -- 0028,2110 is the General Image Module's,
            # and an icon is not the image.
            lossy = _lossy_compression_evidence(ds)
            # An overlay kept in Pixel Data's unused high bits (#755), asked
            # of the header before the decode like the two above.
            in_pixel_overlays = _in_pixel_overlays(ds)
            # Filled by the fallback's T.81 decode when a sample above the
            # stream's precision is read from its low bits (#682); read
            # below only if the decoded array says nothing.
            masked_beyond = {}
            try:
                # Always decompress to raw bytes to ensure sidecar has consistent format (SidecarPixelLoader expects raw)
                # This handles RLE/JPEG/J2K by decoding them now.
                arr, decoded_pi = _decode_pixels(ds, beyond=masked_beyond,
                                                 **decode_kwargs)
                p_bytes = arr.tobytes()
                p_alg = 'zlib'  # Always compress the raw bytes
                # The label has to say what the bytes are, and the bytes
                # are whatever pydicom decoded to -- for every 8-bit YBR
                # family that is RGB, under any transfer syntax, native
                # included; `pixel_array` converts and never touches
                # `PhotometricInterpretation`. `populate_attrs` copied the
                # declared label above, so without this a YBR source would
                # export `YBR_FULL` over RGB bytes, which a conformant
                # reader shows in the wrong colours, or refuses outright
                # for `YBR_FULL_422`. AFTER the decode, unlike the
                # PlanarConfiguration write above, which reads nothing
                # from the array and must stay before it. Written only on
                # difference (an exact comparison here; `_write_str_if_changed`
                # compares by `_cs_spelling`, #1084):
                # an RGB, monochrome or palette source has meta equal to
                # its label and bumps no revision. Not derived from the
                # array's shape -- a 3-sample array is equally RGB or
                # YBR_FULL; the decoder's meta is the one place the colour
                # space is stated.
                if inst.attributes.get("0028,0004") != decoded_pi:
                    inst.set_attr("0028,0004", decoded_pi)
                if high_bit_mismatch is not None:
                    # Rides `meta` like `offset_table_excess`: this may be
                    # a subprocess with no store handle, so `import_files`
                    # writes the row.
                    meta['high_bit_mismatch'] = high_bit_mismatch
                # A sample BitsStored cannot hold, from a stream wider
                # than it: asked of the decoded array, so here.
                precision_mismatch = _precision_mismatch(ds, arr)
                if precision_mismatch is not None:
                    meta['precision_mismatch'] = precision_mismatch
                # And a sample the *stream's own* precision cannot hold:
                # the other question about the same array, asked
                # here for the same reason -- it is the decode that
                # answers it. Plain types, so it rides `meta` out of a
                # spawned worker.
                beyond_precision = _samples_beyond_stream_precision(ds, arr)
                # The masked half (#682), only when the array says
                # nothing: one row per instance, and where BitsStored is
                # wider than the precision the array's own facts, and
                # their words, are the ones that hold.
                if beyond_precision is None and masked_beyond:
                    beyond_precision = dict(masked_beyond)
                if beyond_precision is not None:
                    meta['beyond_precision'] = beyond_precision
                # The decode reads BitsStored bits: pydicom's
                # `correct_unused_bits` clears every bit above them, so an
                # overlay kept there reaches neither the store nor an
                # export, and the loss gets a row. Only when every sample
                # fits BitsStored, which is the "bits were cleared" case;
                # a stream read wider than BitsStored keeps them as sample
                # values and has its own precision row above. Plain types,
                # so it rides `meta` out of a spawned worker.
                if (in_pixel_overlays is not None
                        and _sample_beyond(
                            arr, int(ds.BitsStored),
                            int(ds.get("PixelRepresentation", 0) or 0) == 1)
                        is None):
                    meta['in_pixel_overlay'] = {
                        'overlays': in_pixel_overlays,
                        'bits_stored': int(ds.BitsStored)}
                if lossy is not None:
                    # In the worker, on an Instance nothing has linked yet,
                    # beside the relabel above; the row rides `meta`.
                    inst.set_attr("0028,2110", "01")
                    meta['lossy_compression'] = lossy
            except Exception as e:
                # If decompression fails (missing codec), we cannot ingest safely for sidecar usage.
                # The path rides the meta slot, as in the blanket except
                # below, so the parent's ERROR row can name the file.
                return ({'path': fp}, None, None, None, None, None, None,
                        f"Decompression Failed: {describe_exception(e)}")

        elif any(kw in ds for kw in ("FloatPixelData", "DoubleFloatPixelData")):
            # The float pair rides the sidecar too, which is what makes
            # `_is_routed` true of it: re-reading it from the *source file*
            # would lose the pixels as soon as that file moved, or the
            # session was reopened on another machine.
            #
            # `elif`: PS3.5 Section 8.2 forbids an instance carrying both, and
            # the export prefers the sidecar array whenever there is a
            # loader -- so on a malformed file that carries both, Pixel
            # Data wins here and the float half is genuinely lost, which
            # is exactly what `_is_routed`'s `has_pixel_data` clause
            # still reports. One question, one answer.
            try:
                arr = np.ascontiguousarray(ds.pixel_array)
                # This arm does not pass through `_decode_pixels`, so it
                # normalises byte order itself: a big-endian
                # FloatPixelData decodes to `>f4`, and its `tobytes()`
                # would store byte-swapped values the loader misreads.
                if arr.dtype.byteorder not in ('=', '|'):
                    arr = arr.astype(arr.dtype.newbyteorder('='))
                p_bytes = arr.tobytes()
                p_alg = 'zlib'
                # The dtype the sidecar will have to reconstruct with,
                # taken from the element rather than from `arr.dtype`
                # so that the two ends of the mapping are one table.
                # Kept as an underscore key so it rides
                # `attributes_json` untouched -- `_merge` skips
                # `t.startswith("_")`, the same channel
                # `_ISOCENTER_REDACTION_HASH` uses -- with no schema change.
                inst.attributes[PIXEL_DTYPE_ATTR] = FLOAT_DTYPE_BY_ELEMENT[
                    TAG_FLOAT_PIXEL_DATA if "FloatPixelData" in ds
                    else TAG_DOUBLE_FLOAT_PIXEL_DATA]
            except Exception:  # pylint: disable=broad-except
                # NOT the `return ... "Decompression Failed"` the Pixel
                # Data arm above takes, and the asymmetry is deliberate:
                # an undecodable float source is ingested and fails loudly
                # at export -- `RuntimeError: Lazy load failed ...` from
                # `get_pixel_data()`, one ERROR audit row naming
                # pydicom's own words, `0 of 1` written and a
                # REVIEW_REQUIRED grade. Rejecting it here instead would
                # move that failure to the door and leave the report
                # saying `0 of 0 requested`, a weaker claim about a file
                # that was handed to us.
                #
                # `p_bytes` stays None, so nothing reaches the sidecar and
                # no provenance is recorded.
                p_bytes = None
                p_alg = None

        if p_bytes:
            # Hash the RAW bytes (stable hash)
            p_hash = hashlib.sha256(p_bytes).hexdigest()

        # Extract Waveform Data
        # populate_attrs treats (5400,1010) as routed, and routed
        # elements stay out of the graph whatever their size, so it never
        # reaches the object graph on its own. Pull it out explicitly, exactly as PixelData
        # is handled above, and offload the bytes to the sidecar.
        # Only the first Waveform Sequence item is handled; multi-item
        # sequences (e.g. multiplexed rhythm + median) keep item 0 only.
        #
        # The count is reported back in `meta` rather than kept here,
        # because this function runs in a worker process and cannot reach
        # the audit log. `import_files` warns and records the loss on the
        # far side. It rides in `meta` rather than as a tenth tuple
        # element so the return arity -- unpacked at every call site --
        # does not change.
        w_bytes = None
        w_hash = None
        meta['waveform_groups'] = len(ds.WaveformSequence) if "WaveformSequence" in ds else 0

        if "WaveformSequence" in ds and len(ds.WaveformSequence) > 0:
            wf_item = ds.WaveformSequence[0]
            raw = getattr(wf_item, "WaveformData", None)
            if raw:
                w_bytes = bytes(raw)
                # Little-endian in the sidecar, whatever the source:
                # `decode_samples` reads `<` and both exporters write these
                # bytes back verbatim. The word is the sample, and
                # (5400,1004) is what says how wide a sample is -- `OW`
                # holds 32-bit samples too. The hash below is of what is
                # stored, because the sidecar's contract is what `read_raw`
                # returns.
                w_bytes = _stored_byte_order(
                    w_bytes, wf_item[0x54001010].VR, "5400,1010",
                    (("5400,0100", 0),),
                    getattr(wf_item, "original_encoding",
                            (None, None))[1] is False,
                    unconverted,
                    getattr(wf_item, "WaveformBitsAllocated", None))
                w_hash = hashlib.sha256(w_bytes).hexdigest()

        # The samples of groups 1..n are discarded just above; their
        # sequence items go with them. `populate_attrs` walks the whole
        # sequence, so without this the graph would hold one item per
        # group while the sidecar holds one group's bytes, and the export
        # would declare a multiplex group with no Waveform Data for it.
        # (5400,1010) is Type 1 (PS3.3 C.10.9): a conformant reader may
        # reject such a file, and a trusting one reads
        # `NumberOfWaveformSamples` with nothing behind it.
        #
        # Dropped at ingest rather than at export because the graph is
        # what every consumer reads -- the DICOM writer, the WFDB record,
        # the annotation bridge, the PHI report. Patching the writer
        # alone would leave the rest describing a group whose samples
        # this pipeline does not have. Nothing is hidden by dropping
        # them: `import_files` warns and files the DATA_LOSS entry from
        # `meta['waveform_groups']`, which still carries the source's
        # original group count. The items are dropped because the samples
        # are; if the samples of other groups are ever kept, this must
        # stop dropping their items.
        wf_seq = inst.sequences.get("5400,0100")
        if wf_seq is not None and len(wf_seq.items) > 1:
            del wf_seq.items[1:]

            # And what ingest had to say about their byte order:
            # a row about an element of a discarded group would say its
            # bytes were kept, and the group's own DATA_LOSS row is the
            # true account of them. The Waveform Sequence here is the
            # instance's, so its groups are the first step of a path.
            unconverted[:] = [
                u for u in unconverted
                if not (u[1] and u[1][0][0] == "5400,0100"
                        and u[1][0][1] >= 1)]

            # And the references to what the del removed.
            # Waveform Annotation Sequence (0040,B020) sits at instance
            # level and names a multiplex group by the ordinal of its
            # Waveform Sequence item (PS3.3 C.10.10.1.1), so the del
            # above turns any annotation on groups 1..n into a
            # reference to an item the exported file does not carry.
            # Filtered on (group, channel) pairs, never renumbered --
            # the ordinal is positional, and renumbering would make the
            # file internally consistent and wrong about the source.
            # Counts ride `meta` like `waveform_groups` above: this
            # worker may be in a subprocess, so `import_files` files
            # the loss on the far side.
            ann_dropped, ann_rewritten, ann_groups = \
                filter_dangling_annotation_refs(
                    inst, kept_items=len(wf_seq.items))
            meta['dropped_annotations'] = ann_dropped
            meta['rewritten_annotations'] = ann_rewritten
            meta['dropped_annotation_groups'] = ann_groups

        # The result has to cross the process boundary, and the pool pickles
        # it in its own hand-back, outside this `try`. A result that cannot
        # be pickled would raise there, and the parent cannot catch it per
        # file: `executor.map` re-raises at the point of iteration and
        # cancels every future queued behind it, and `run_parallel` is
        # called without a per-item arm -- so one such file would lose the
        # whole pass, with no row. Asked here, it is one failed file on the
        # channel every other failure uses. `_process_safe` handles the
        # known unpicklable value; this is the guarantee for the next one.
        #
        # `(meta, inst)` and not `inst` alone: `meta` carries live objects
        # too (the nested pixel candidates, among others). The other five
        # slots are `bytes`, `str` or `None` and always pickle, and the
        # pixel bytes are the expensive part, so they are left out. On
        # every strategy, threads included, where nothing is pickled: one
        # answer per file whatever the pool, and an unpicklable instance
        # admitted on threads is a graph no process worker can later take.
        try:
            pickle.dumps((meta, inst), protocol=pickle.HIGHEST_PROTOCOL)
        except Exception as e:  # pylint: disable=broad-exception-caught
            return ({'path': fp}, None, None, None, None, None, None,
                    f"{_UNCROSSABLE_RESULT}: "
                    f"{describe_exception_without_paths(e)}")

        return (meta, inst, p_bytes, p_hash, p_alg, w_bytes, w_hash, None)
    except Exception as e:
        # `{'path': fp}` rather than None in the meta slot, so the
        # parent can name the file in its ERROR row without parsing the
        # prose. The reason travels as the error string; the arity --
        # unpacked at every call site -- does not change.
        return ({'path': fp}, None, None, None, None, None, None,
                describe_exception(e))


@dataclass
class IngestSummary:
    """What `ingest()` did with each file it found.

    A file takes exactly one of five routes. A declined file is not
    recorded as imported, so a second offer of it declines it again.

    Attributes:
        ingested (int): Files read into the graph.
        failures (List[Tuple[str, str]]): `(path, reason)` per rejected
            file, the same pair that its `ERROR` audit row carries. The
            path is the file's path as walked; the reason is on one line,
            with each character that is not printable written as its
            escape (#1076).
        declined (int): Files refused because the session already holds
            their SOP Instance UID, as another instance's UID or as a
            redacted instance's UID before redaction. It also counts files
            whose Study Instance UID is held by a patient with a different
            Patient ID (#745). Each has a `WARNING` audit row and is not
            read into the store.
        skipped (int): Files already in the store, not read again.
        hidden (int): Files that the directory walk found whose name starts
            with `.` (`.DS_Store`, AppleDouble `._*`). They are not read
            (#795). A directory whose name starts with `.` is walked, and
            a file named directly is read whatever its name.
        failed (int): `len(failures)`.
    """
    ingested: int = 0
    #: `(path, reason)` per rejected file. It is the same pair that the `ERROR`
    #: audit row carries, so the summary and the trail cannot disagree. The
    #: reason is flattened to one line and made printable as the row's is
    #: (#1076); the path is as walked.
    failures: List[Tuple[str, str]] = field(default_factory=list)
    declined: int = 0
    skipped: int = 0
    # Last, so the four fields before it keep their positions (#795).
    hidden: int = 0

    @property
    def failed(self) -> int:
        """How many files were rejected."""
        return len(self.failures)


class DicomImporter:
    """
    Handles scanning of folders/files and ingesting them into the Object Graph.

    Optimized for parallel processing using `run_parallel` and Eager Ingestion methods.
    """
    @staticmethod
    def import_files(file_paths: List[str], store: DicomStore, executor=None,
                     sidecar_manager=None, store_backend=None,
                     on_executor_broken=None, on_linked=None, uid_root=None):
        """
        Parses a list of files or directories. Recurses into directories to find all files.

        Identifies new files (not already in the store), reads them in parallel,
        and links them into the provided DicomStore's hierarchy (Patient/Study/Series).

        Args:
            file_paths (List[str]): List of file or directory paths to scan.
            store (DicomStore): The active store to populate.
            executor (optional): Shared ProcessPoolExecutor.
            sidecar_manager (optional): Manager for persisting pixel data immediately.
            store_backend (optional): SqliteStore used to register sidecar
                blob references. Waveform blobs are invisible to compaction
                unless recorded here.
            on_executor_broken (optional): Called with `executor` when a
                worker process of that pool ends during the import, which
                leaves the pool unusable. The import itself carries on:
                see `_ingest_results`. Called from inside the
                import, so it should only record; `Session.ingest()`
                passes `list.append` and replaces the pool afterwards.
            on_linked (optional): Called with no argument once per file,
                after the file is linked into the graph. `Session.ingest()`
                counts with it, so that an ingest that raises can tell
                whether it linked anything to save (#666). It should only
                record.
            uid_root (optional): The configuration's `uid_root` (#858): a
                study or series this store renamed is found again under
                the replacement minted under it.

        Returns:
            IngestSummary: what reached the graph and what did not. A
            per-file failure is in `failures`, not only on the console,
            with an `ERROR` audit row when `store_backend` is given.
        """
        all_files = []
        # Skipped, not read: a `.DS_Store` or an AppleDouble `._*` file read
        # would be a rejected file with an `ERROR` row, which costs every
        # folder a Mac has touched its PASS. Counted, so a DICOM file
        # named `.foo.dcm` does not vanish without a trace (#795).
        # Directories are not filtered: a hidden one is walked.
        hidden = 0
        for path in file_paths:
            if os.path.isfile(path):
                all_files.append(path)
            elif os.path.isdir(path):
                for root, _, filenames in os.walk(path):
                    for filename in filenames:
                        if filename.startswith('.'):
                            hidden += 1
                            continue
                        all_files.append(os.path.join(root, filename))
        # `os.walk` order is the filesystem's -- APFS lists neither sorted
        # nor in creation order, HFS+ lists sorted -- and ingest keeps the
        # first file linked for a duplicated SOP Instance UID, so without
        # this the same folder would keep a different file on a different
        # volume. The key is the path string as built
        # above, the one the declined row prints: not `abspath` or
        # `realpath`, which would reorder a symlinked tree, and not
        # locale-aware, which would differ by machine.
        all_files.sort()

        known_paths = store.get_ingested_paths()
        new_files = [fp for fp in all_files
                     if os.path.abspath(fp) not in known_paths]

        logger = get_logger()
        skipped_count = len(all_files) - len(new_files)
        if skipped_count > 0:
            logger.info(f"Skipping {skipped_count} already imported files.")

        if not new_files:
            return IngestSummary(skipped=skipped_count, hidden=hidden)

        logger.info(f"Importing {len(new_files)} files (Parallel Eager Ingest)...")

        # 1. Build Fast Lookup Maps (O(1))
        patient_map = {p.patient_id: p for p in store.patients}
        study_map = {}  # Key: study_uid -> Study
        series_map = {}  # Key: series_uid -> Series
        # Which patient holds each study: a file with no Patient ID
        # belongs to the patient of its study, so the study is looked up
        # before any patient is created.
        study_owner = {}  # Key: study_uid -> Patient
        id_less_files = 0

        # Every SOP Instance UID the session already holds, and the
        # instance holding it. Seeded from the graph, which equals
        # the store at open (`Session.__init__` loads it all), so a file
        # duplicating a *stored* instance is caught exactly like one
        # duplicating an instance ingested a moment ago in this loop.
        held = {}

        # Populate deep maps
        for p in store.patients:
            for st in p.studies:
                study_map[st.study_instance_uid] = st
                study_owner[st.study_instance_uid] = p
                for se in st.series:
                    series_map[se.series_instance_uid] = se
                    for held_inst in se.instances:
                        held.setdefault(held_inst.sop_instance_uid, held_inst)

        # 2. Parallel Execution
        # OPTIMIZATION: Use return_generator=True to stream results.
        # This prevents accumulating result tuples (with huge p_bytes) in a list (O(N) memory).
        # We process each result immediately and discard it (O(1) memory).
        # OPTIMIZATION: chunksize=1 to prevent buffering multiple large files in IPC queue
        #
        # The strategy is resolved here, once, and handed to
        # `run_parallel` as `strategy=`, which then ignores its own
        # resolution keywords -- so `chunksize`, `desc` and the progress
        # bar live in this call and nowhere else. Resolved here because
        # this is the one frame that can say what the strategy is worth
        # to ingest: see the warning below.
        strategy = _resolve_strategy(None, 1, None, False, False, True,
                                     "Ingesting", None)
        # `ingest()` hands in the session's `ProcessPoolExecutor`, which
        # `_run_on_shared_executor` uses as given, so a threads lever the
        # strategy granted reaches nothing. Say so, once per call that
        # dispatches, where the operator who set the variable will look
        # for its effect: it names only the knob that was set, says the
        # result is correct, and bounds itself. The conditions are each
        # load-bearing:
        #   - `threads_requested_by`, not `use_threads`: a free-threaded
        #     build resolves to threads with nothing set, and warning
        #     there would be a line on every 3.14t ingest about a
        #     variable nobody touched;
        #   - `use_threads` as well: when recycling beat the request,
        #     the warning emitted inside `run_parallel`, which already
        #     names `ingest()`, is the one line;
        #   - an executor that is not a thread pool: with none,
        #     `run_parallel` builds its own pool and honours the lever,
        #     and a `ThreadPoolExecutor` is already threads.
        # Here and not in `run_parallel`, because "ingest() has no threads
        # mode" is ingest's knowledge; a future caller that hands in a
        # process pool on purpose has promised nothing about the lever.
        # After the `not new_files` return, so an ingest with nothing to
        # read is silent, and before the dispatch, so a dispatch that
        # raises cannot swallow it.
        if (strategy.threads_requested_by is not None
                and strategy.use_threads
                and executor is not None
                and not isinstance(executor,
                                   concurrent.futures.ThreadPoolExecutor)):
            logger.warning(
                "%s had no effect on this ingest(). ingest() runs on the "
                "session's own process pool, so it ran in processes and "
                "its result is unaffected. The variable still applies to "
                "audit(), scan_pixel_content() and redact() in this "
                "process; ingest() has no threads mode.",
                strategy.threads_requested_by)
        # The recycling lever has the same shape one rank up.
        # `_resolve_strategy` read `ISOCENTER_MAX_TASKS_PER_CHILD` into
        # the strategy, and the session's `ProcessPoolExecutor` -- built
        # once at `Session()` with no `max_tasks_per_child`, and used as
        # given -- never recycles a worker.
        #
        # Do not "just pass the kwarg" to honour it.
        # `ProcessPoolExecutor(max_tasks_per_child=)` DEADLOCKS `map` on
        # 3.12, the floor, the first time a worker actually has to be
        # replaced (macOS spawn; 3.14 and 3.14t are fine), so it would
        # hang `ingest()` rather than recycle it; the recycling pool
        # replaces whole one-worker processes instead (#885), which a
        # warm shared pool is not. And the pool is built once at
        # `Session()`: a variable read there would be the one
        # construction-time read of a precedence lever in the package,
        # and set after the session opened it would be ignored in the
        # same silence one step later.
        # The conditions:
        #   - `maxtasksperchild`, which this call never passes as an
        #     argument, so any value in the strategy is the variable's;
        #     the name comes from `processes_requested_by`, the
        #     attribution field, rather than being spelled here;
        #   - `threads_request_overridden_by is None`: with
        #     `ISOCENTER_FORCE_THREADS` also set, the warning emitted
        #     inside `run_parallel`, which already says that `ingest()`
        #     takes no lever, is the one line;
        #   - any caller-supplied executor. Unlike the threads case, no
        #     pool type is exempted, deliberately:
        #     `ProcessPoolExecutor._max_tasks_per_child` and
        #     `Pool._maxtasksperchild` could be read to tell a recycling
        #     pool from one that is not, but both are private, no caller
        #     hands one in, and a pool recycling at some other interval
        #     would still not be the one the variable names. With none,
        #     `run_parallel` builds the recycling pool itself.
        if (strategy.maxtasksperchild is not None
                and strategy.threads_request_overridden_by is None
                and executor is not None):
            logger.warning(
                "%s had no effect on this ingest(). ingest() runs on the "
                "session's own process pool, which never recycles its "
                "workers, so it ran without recycling and its result is "
                "unaffected. The variable still applies to audit(), "
                "scan_pixel_content(), discover_redaction_zones() and "
                "redact() in this process, and export() always recycles "
                "every 25 tasks; ingest() has no recycling.",
                strategy.processes_requested_by)
        #
        # `ordered=True` keeps the results in the sorted order above on
        # the one path that would otherwise yield by arrival: the
        # recycling pool, which a direct `import_files(executor=None)`
        # reaches under `ISOCENTER_MAX_TASKS_PER_CHILD`. The session's
        # shared executor is ordered already.
        #
        # `_ingest_results` makes that dispatch through `run_parallel`,
        # still this module's binding, and survives a worker process that
        # ends: the file it ended on comes back in its own slot as
        # a failed result, which the `err is not None` arm below records
        # like any other rejected file, and the rest come back in order.
        results = _ingest_results(new_files, executor, strategy,
                                  on_executor_broken)

        # 3. Aggregation (Streaming)
        #
        # Snapshotted once, before the loop. Nothing this loop appends to
        # the graph carries a retired identity -- only `regenerate_uid()`
        # writes one -- so a snapshot taken here cannot go stale during
        # it, and re-querying per result would walk the whole graph once
        # per file.
        superseded = store.get_superseded_uids()
        # The project secret, only if the store already holds one:
        # a study or series this store replaced is found again under the
        # replacement of the UID a new file carries. Read-only, so ingest
        # still never creates a secret; a store without one has replaced
        # nothing.
        uid_secret = (store_backend._project_secret_if_present()
                      if hasattr(store_backend, "_project_secret_if_present")
                      else None)
        # The roots a renamed study or series may be held under: the one
        # in force, `2.25.`, and each the store already minted under
        # (#858, owner ruling R2). Read once; ingest mints nothing.
        from .privacy import _minted_roots  # pylint: disable=import-outside-toplevel
        uid_roots = (uid_root, None, *_minted_roots(
            [*study_map, *series_map], uid_secret))

        # The sidecar gate for sites 1-3 below. Every frame this loop
        # appends is written under it, per result, so no append can land
        # in a file `compact_sidecar` is replacing. Callers that pass a
        # bare `DicomStore` and no backend (the fixture generators, say)
        # have no store to gate on and no compaction to race, so they get
        # a no-op.
        gate = (store_backend._hold_sidecar_gate
                if hasattr(store_backend, "_hold_sidecar_gate")
                else contextlib.nullcontext)
        # Three refusals, counted apart so the closing log line can say
        # which one happened; `IngestSummary.declined` is their sum.
        declined_superseded = 0
        declined_duplicate = 0
        declined_shared_study = 0
        high_bit_rows = 0
        lossy_rows = 0
        precision_rows = 0
        beyond_precision_rows = 0
        byte_order_rows = 0
        ambiguous_unsigned_rows = 0
        in_pixel_overlay_rows = 0
        count = 0
        failures: List[Tuple[str, str]] = []

        def _record_failure(path, reason):
            """One rejected file: the log line, the summary, the trail.

            Logs at ERROR, appends `(path, reason)` to the summary's
            failures, and, with a store, writes an `ERROR` audit row whose
            entity is the path. The row bars the PASS grade.
            """
            # `ERROR`, not `DATA_LOSS`: loss rows describe elements missing
            # from data that *was* ingested, and this file never entered
            # the store. The path stands in the entity column because a
            # file that failed to parse has no SOP Instance UID, as in
            # `_report_export_failures`. Flattened and pipe-escaped: the
            # detail is rendered straight into a markdown table row.
            #
            # The reason is flattened for the summary too, so the summary
            # and the row hold one reason (the docstring's "the same
            # pair"), and every character that is not printable is
            # written as its escape (#1076): a label quoted by pydicom can
            # hold a raw ESC, which a terminal printing the console line
            # runs. **The key and the summary's path stay as walked**,
            # ESC included: they are what the caller opens the file with.
            # Only the copy of the path inside the text is escaped.
            text = printable(" ".join(str(reason).split()))
            detail = " ".join(
                f"Ingest failed for {printable(str(path))}: {text}".split()
            ).replace("|", "\\|")
            logger.error(detail)
            failures.append((path, text))
            if store_backend is not None:
                store_backend.log_audit(
                    action_type="ERROR", entity_uid=path, details=detail)

        # The rows the file being linked owes (#997). Each fact's row is
        # built as the file's header is read, here, and queued only once
        # nothing but the link is left: a file refused before its link
        # (`Linkage Failed`) gets no row but its `ERROR`. Cleared for each
        # file. The log lines are not deferred: a log line is a reading of
        # the file, and the trail is the record of what the store holds.
        # Not the declined arms above the frame write (each is the file's
        # own outcome) and not `record_blob_ref` (blob rows, which
        # compaction reconciles, #943).
        owed: List[Dict[str, Any]] = []

        def _owe(**row):
            """Owe one `log_audit` row for the file being linked."""
            owed.append(row)

        def _record_high_bit(uid, detail):
            """One HighBit row, at the top level or on a carried icon.

            Logs the first five at WARNING, then one suppression line, and
            owes a `WARNING` audit row for every one (`_owe`).
            """
            # One counter and one suppression line for both depths: it is
            # one fact about the header, and a cohort whose every instance
            # carries a mismatched icon as well as a mismatched frame must
            # not print twice the lines the cap promises.
            nonlocal high_bit_rows
            high_bit_rows += 1
            if high_bit_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif high_bit_rows == 6:
                logger.warning(
                    "... (suppressing further per-instance "
                    "messages for HighBit other than BitsStored "
                    "- 1) ...")
            _owe(
                action_type="WARNING", entity_uid=uid, details=detail)

        def _record_lossy(uid, detail):
            """One LossyImageCompression row, on its own log cap."""
            # Its own counter, not the HighBit one: a cohort of near-lossless
            # files must not suppress a header fact about another file
            # before its first line is printed.
            nonlocal lossy_rows
            lossy_rows += 1
            if lossy_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif lossy_rows == 6:
                logger.warning(
                    "... (suppressing further per-instance messages for "
                    "LossyImageCompression recorded from the pixel data) "
                    "...")
            _owe(
                action_type="WARNING", entity_uid=uid, details=detail)

        def _record_in_pixel_overlay(uid, detail):
            """One in-pixel overlay row (#755), on its own log cap."""
            # `DATA_LOSS`, scoped STANDARD: an overlay dropped from an
            # ordinary image is what the ungraded scope is for (owner
            # ruling Q1-B), so the row is reported and the grade does not
            # move. Its own counter, for `_record_lossy`'s reason.
            nonlocal in_pixel_overlay_rows
            in_pixel_overlay_rows += 1
            if in_pixel_overlay_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif in_pixel_overlay_rows == 6:
                logger.warning(
                    "... (suppressing further per-instance messages for "
                    "an overlay in Pixel Data's unused bits) ...")
            _owe(
                action_type="DATA_LOSS", entity_uid=uid, details=detail,
                loss_scope=LOSS_SCOPE_STANDARD)

        def _record_byte_order(uid, detail):
            """One big-endian byte-order row, on its own log cap."""
            nonlocal byte_order_rows
            byte_order_rows += 1
            if byte_order_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif byte_order_rows == 6:
                logger.warning(
                    "... (suppressing further per-element messages for "
                    "big-endian values whose byte order could not be "
                    "converted) ...")
            _owe(
                action_type="WARNING", entity_uid=uid, details=detail)

        def _record_ambiguous_unsigned(uid, detail):
            """One #700 row, on its own log cap; the row is per element."""
            nonlocal ambiguous_unsigned_rows
            ambiguous_unsigned_rows += 1
            if ambiguous_unsigned_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif ambiguous_unsigned_rows == 6:
                logger.warning(
                    "... (suppressing further per-element messages for "
                    "Implicit VR values held unsigned with no Pixel "
                    "Representation) ...")
            _owe(
                action_type="WARNING", entity_uid=uid, details=detail)

        def _record_precision(uid, detail):
            """One stream-precision row, top level or icon, on its own cap."""
            # Its own counter, for `_record_lossy`'s reason: a cohort of
            # 12-bit streams under BitsStored 8 must not suppress another
            # file's HighBit line before it is printed. One counter for both
            # depths, for `_record_high_bit`'s.
            nonlocal precision_rows
            precision_rows += 1
            if precision_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif precision_rows == 6:
                logger.warning(
                    "... (suppressing further per-instance messages for "
                    "a stream wider than BitsStored) ...")
            _owe(
                action_type="WARNING", entity_uid=uid, details=detail)

        def _record_beyond_precision(uid, detail):
            """One over-precision row, top level or icon, on its own cap."""
            # Its own counter, for `_record_lossy`'s reason: one rule, one
            # cap, so a cohort that trips this rule cannot suppress another
            # file's HighBit or BitsStored line before it is printed. One
            # counter for both depths, as `_record_precision` has.
            nonlocal beyond_precision_rows
            beyond_precision_rows += 1
            if beyond_precision_rows <= 5:
                logger.warning(f"{uid}: {detail}")
            elif beyond_precision_rows == 6:
                logger.warning(
                    "... (suppressing further per-instance messages for "
                    "a sample beyond the stream's own precision) ...")
            _owe(
                action_type="WARNING", entity_uid=uid, details=detail)

        for meta, inst, p_bytes, p_hash, p_alg, w_bytes, w_hash, err in results:
            # `is not None`, not truthiness. An empty reason is still a
            # failure: `str(KeyError())` is `''`, and with `inst` None too
            # a falsy test would count the file nowhere -- no failure, no
            # audit row, not declined, not skipped. Every failing return in
            # `ingest_worker` carries a non-None reason and the success
            # return carries None.
            if err is not None:
                _record_failure((meta or {}).get('path', '<unknown>'), err)
                continue
            if inst:
                owed.clear()
                try:
                    # Above the sidecar write, deliberately. This file is
                    # the un-redacted original of an image the store
                    # already holds in redacted form -- it kept its SOP
                    # Instance UID while the redacted copy took a
                    # generated one, so nothing else in the graph can tell
                    # they are the same image. Linking it back in puts the
                    # burned-in identifier into the store, the sidecar and
                    # the export, and `persist_pixel_data` does not
                    # de-duplicate, so a write here would also strand the
                    # frame.
                    supersedes = superseded.get(inst.sop_instance_uid)
                    if supersedes:
                        # UID replacement moves the identity too, so the
                        # file is not always an un-redacted original: it
                        # may be the source of an instance `anonymize()`
                        # renamed. Either way the store already holds this
                        # image.
                        detail = (
                            f"Not importing {inst.file_path}: SOP Instance "
                            f"UID {inst.sop_instance_uid} is the identity "
                            f"instance {supersedes} held before this store "
                            f"replaced it (redaction or UID replacement), and "
                            f"this session already holds that instance. The "
                            f"file carries the source identifiers, and the "
                            f"un-redacted pixels if it was redacted.")
                        declined_superseded += 1
                        # First five individually, as
                        # `scan_burned_in_annotations` does: a re-run over
                        # a large redacted cohort would otherwise print a
                        # line per file. The audit row is per file
                        # regardless -- it is the compliance trail, and
                        # DATA_LOSS rows are per instance for the same
                        # reason. The log lines are a rendering of those
                        # rows, so tests do not pin their wording.
                        if declined_superseded <= 5:
                            logger.warning(detail)
                        elif declined_superseded == 6:
                            logger.warning(
                                "... (suppressing further per-file messages "
                                "for superseded sources) ...")
                        # Written in the parent, where the store handle is.
                        # Guarded because some callers pass a bare
                        # `DicomStore` and no backend at all.
                        if store_backend is not None:
                            store_backend.log_audit(
                                action_type="WARNING",
                                entity_uid=inst.sop_instance_uid,
                                details=detail)
                        continue

                    # A second instance with an SOP Instance UID the
                    # session already holds. The store is keyed on that
                    # UID and its upsert is `ON CONFLICT DO UPDATE`, so
                    # linking this one would let the next `save()`
                    # overwrite the holder's row -- series, pixels and
                    # all -- with whichever was linked last. Keep the
                    # first, decline the rest, and say so.
                    #
                    # Above the sidecar write, for the reason above:
                    # nothing de-duplicates a frame, so writing and then
                    # declining would strand it. And a `WARNING`, not
                    # `DATA_LOSS`: this file never entered the store, so no
                    # element of data that was ingested is smaller than it
                    # claims. `WARNING` rows are exceptions in the report
                    # and bar PASS.
                    #
                    # "First" is first in path order among the files new
                    # to this call -- `all_files` is sorted and results
                    # are consumed in submission order -- and an instance
                    # the session already held beats every new file,
                    # because `held` is seeded from the graph.
                    holder = held.get(inst.sop_instance_uid)
                    if holder is not None:
                        holder_path = holder.source_path or holder.file_path
                        holder_words = (
                            f"the instance ingested from {holder_path}"
                            if holder_path else
                            "an instance in this session that has no "
                            "source file")
                        detail = " ".join((
                            f"Not importing {inst.file_path}: SOP Instance "
                            f"UID {inst.sop_instance_uid} is already held by "
                            f"{holder_words}. A "
                            f"session holds one instance per SOP Instance "
                            f"UID; the first was kept and this file was not "
                            f"read into the store.").split()
                        ).replace("|", "\\|")
                        declined_duplicate += 1
                        if declined_duplicate <= 5:
                            logger.warning(detail)
                        elif declined_duplicate == 6:
                            logger.warning(
                                "... (suppressing further per-file messages "
                                "for duplicate SOP Instance UIDs) ...")
                        if store_backend is not None:
                            store_backend.log_audit(
                                action_type="WARNING",
                                entity_uid=inst.sop_instance_uid,
                                details=detail)
                        continue

                    # A study another patient already holds (#745). Linked,
                    # this patient's file would be exported under the
                    # holder's pseudonym, folder and shifted Study Date,
                    # beside an empty patient of its own, and nothing would
                    # say so. Declined above the sidecar write for the
                    # duplicate's reason, with the same "first" (path
                    # order, the store's own studies first). The lookup is
                    # the linkage block's below, read early; `held` is not
                    # touched. The row names the file and the instance,
                    # never a Patient ID, as no linkage row does.
                    shared_sid = _held_under(study_map, meta['sid'], uid_secret,
                                             uid_roots)
                    if (shared_sid in study_map and _held_by_another_patient(
                            study_owner.get(shared_sid), meta, uid_secret)):
                        detail = (
                            f"Not importing {inst.file_path}: its Study "
                            f"Instance UID is held by a patient with a "
                            f"different Patient ID, and one study belongs to "
                            f"one patient. Instance {inst.sop_instance_uid} "
                            f"was not read into the store.")
                        declined_shared_study += 1
                        if declined_shared_study <= 5:
                            logger.warning(detail)
                        elif declined_shared_study == 6:
                            logger.warning(
                                "... (suppressing further per-file messages "
                                "for studies held by another patient) ...")
                        if store_backend is not None:
                            store_backend.log_audit(
                                action_type="WARNING",
                                entity_uid=inst.sop_instance_uid,
                                details=detail)
                        continue

                    # Persist Pixels to Sidecar (Main Thread Sequential Write)
                    #
                    # Site 1 of six. The gate is taken per result
                    # around the append, not around the whole loop: a
                    # 10k-file ingest must not hold it for its duration,
                    # or a background save queued behind it expires at
                    # `_SIDECAR_GATE_TIMEOUT_S` on any real dataset. This
                    # site records no blob row -- the pixel row is
                    # committed by the `save(sync=True)` that ends
                    # `ingest()`, under site 6's gate -- and the offset
                    # stays valid between the two because `ingest()`
                    # holds the pass-lock, so no compaction can run.
                    # The `except Exception` arm below runs with the
                    # gate released, so a failing result cannot hold it
                    # while `_record_failure` writes an audit row.
                    if p_bytes and sidecar_manager:
                        with gate():
                            off, leng = sidecar_manager.write_frame(p_bytes, p_alg)
                        # `pixel_hash=p_hash`, explicitly. A loader built
                        # with no hash has nothing to compare, and `save()`
                        # keeps this loader object -- so another frame's
                        # bytes at this offset would read back as this
                        # instance's pixels. `p_hash` is `sha256(p_bytes)`,
                        # the stored bytes the check reads. Passed rather
                        # than left to the loader's fallback to
                        # `inst._pixel_hash`, which would make it depend on
                        # the order of these two lines.
                        inst._pixel_loader = SidecarPixelLoader(
                            sidecar_manager.filepath, off, leng, p_alg,
                            instance=inst, pixel_hash=p_hash)
                        inst._pixel_hash = p_hash

                    # HighBit other than BitsStored - 1. A `WARNING`, from
                    # the frozen action types: the file's own header is
                    # non-conformant (PS3.5 8.1.1), which is a fact about
                    # the user's data, so it bars PASS. One row per
                    # instance, as the declined rows above are; the log is
                    # capped the same way, so a large legacy cohort prints
                    # five lines and a suppression line. Owed, not
                    # written (`_owe`): a file's rows are built as it is
                    # read and queued once nothing but the link is left, so
                    # a file refused before its link gets no row (#997).
                    high_bit = meta.get('high_bit_mismatch')
                    if high_bit:
                        _record_high_bit(inst.sop_instance_uid,
                                         _high_bit_words(high_bit))

                    # A stream wider than BitsStored, read by the stream.
                    # A `WARNING` for HighBit's
                    # reason: a fact about the file's own header, which
                    # bars PASS. Beside it, on its own log cap.
                    wider = meta.get('precision_mismatch')
                    if wider:
                        _record_precision(inst.sop_instance_uid,
                                          _precision_words(wider))

                    # A sample the stream's own declared precision cannot
                    # hold. A `WARNING` on the same terms as the
                    # row above and for the same reason: a value that
                    # cannot be trusted across readers is a review, not a
                    # loss. Both can fire for one file -- they are
                    # different facts, and suppressing either would leave
                    # a reader guessing which they had checked.
                    beyond = meta.get('beyond_precision')
                    if beyond:
                        _record_beyond_precision(
                            inst.sop_instance_uid,
                            _beyond_precision_words(beyond))

                    # LossyImageCompression recorded from the pixel data.
                    # A `WARNING`: the stamp is a
                    # permanent claim this library derived, and the row is
                    # what makes it reviewable; it bars PASS. After both
                    # declined `continue`s, like the HighBit row.
                    lossy = meta.get('lossy_compression')
                    if lossy:
                        _record_lossy(inst.sop_instance_uid,
                                      _lossy_compression_words(lossy))

                    # An overlay in Pixel Data's unused high bits, cleared
                    # by the decode (#755). After both declined
                    # `continue`s, like the rows above.
                    overlay = meta.get('in_pixel_overlay')
                    if overlay:
                        _record_in_pixel_overlay(
                            inst.sop_instance_uid,
                            _in_pixel_overlay_words(overlay))

                    # The frames `ingest_worker` dropped because the
                    # offset table named more than NumberOfFrames
                    # declares. Scoped SIGNAL, as the multiplex groups
                    # below are: what was discarded is acquired image
                    # data, so the run is reported AND graded, and an
                    # instance that lost frames does not PASS. SIGNAL
                    # rather than a new scope word, because the scope
                    # vocabulary is frozen.
                    excess = meta.get('offset_table_excess')
                    if excess:
                        table_frames, declared, _declared_raw, _table = excess
                        detail = (f"{frame_count_mismatch_words(excess)}. "
                                  f"Kept the first {declared} and discarded "
                                  f"{table_frames - declared}.")
                        logger.warning(f"{inst.sop_instance_uid}: {detail}")
                        _owe(
                            action_type="DATA_LOSS",
                            entity_uid=inst.sop_instance_uid,
                            details=detail,
                            loss_scope=LOSS_SCOPE_SIGNAL)

                    # Native bytes beyond the declared frames that are not
                    # a frame (#1090). STANDARD, by owner ruling
                    # (2026-11-22): the bytes are not a frame, and the
                    # export is no less complete as an image without
                    # them, so the row is listed and does not cost PASS.
                    trailing = meta.get('native_trailing')
                    if trailing:
                        logger.warning(f"{inst.sop_instance_uid}: {trailing}")
                        _owe(
                            action_type="DATA_LOSS",
                            entity_uid=inst.sop_instance_uid,
                            details=trailing,
                            loss_scope=LOSS_SCOPE_STANDARD)

                    # Multi-rate records are not supported, so the groups
                    # are dropped; the drop must never be silent. A record
                    # whose groups were dropped without a word is
                    # indistinguishable from one that only ever had a
                    # single group.
                    groups = meta.get('waveform_groups', 0)
                    if groups > 1:
                        dropped = groups - 1
                        detail = (f"WaveformSequence carried {groups} multiplex "
                                  f"groups; kept group 0 and discarded "
                                  f"{dropped}. Multi-rate records are not yet "
                                  f"supported.")
                        logger.warning(f"{inst.sop_instance_uid}: {detail}")
                        # The log line alone is not a compliance trail: it
                        # goes to a file the user may never open. The audit
                        # entry is what puts this in the record.
                        #
                        # Scoped SIGNAL, so it is reported AND graded:
                        # the run does not PASS. The tag is standard --
                        # Waveform Sequence (5400,0100), an even group --
                        # but what was discarded is acquired signal, and a
                        # 12-lead ECG must not come out holding group 0
                        # under a PASS grade, as parity would grade it.
                        # Still not PRIVATE:
                        # the scope states what the element was, and
                        # this one was neither private nor routine.
                        _owe(
                            action_type="DATA_LOSS",
                            entity_uid=inst.sop_instance_uid,
                            details=detail,
                            loss_scope=LOSS_SCOPE_SIGNAL)

                    # Annotations whose references the group discard
                    # left dangling. Dropping them without a row would be
                    # the silent truncation above, one element over; the
                    # WFDB bridge reports its equivalent drop, and the two
                    # paths must not differ in whether the user is told.
                    #
                    # Scoped STANDARD, not SIGNAL: an annotation is a
                    # mark *about* the signal, and the acquired-samples
                    # loss it described already costs the run its PASS
                    # via the SIGNAL row above. Grading this row too
                    # would double-charge one loss under two entries.
                    ann_dropped = meta.get('dropped_annotations', 0)
                    ann_rewritten = meta.get('rewritten_annotations', 0)
                    if ann_dropped or ann_rewritten:
                        # One row per instance, not one per mark: a cart
                        # that marks forty beats on a discarded group
                        # must not fill section 3 of the report with
                        # forty near-identical lines. The count is of
                        # annotations and the list is of distinct
                        # groups, because they answer different
                        # questions. No pipes in the prose -- the report
                        # renders this into one markdown table cell.
                        ordinals = meta.get('dropped_annotation_groups', [])
                        group_ref = (
                            f"multiplex "
                            f"{'group' if len(ordinals) == 1 else 'groups'} "
                            f"{', '.join(str(g) for g in ordinals)}")
                        parts = []
                        if ann_dropped:
                            parts.append(
                                f"Dropped {ann_dropped} waveform "
                                f"{'annotation' if ann_dropped == 1 else 'annotations'}"
                                f" whose only references named discarded "
                                f"{group_ref}")
                        if ann_rewritten:
                            parts.append(
                                f"removed references to discarded "
                                f"{group_ref} from {ann_rewritten} "
                                f"{'annotation' if ann_rewritten == 1 else 'annotations'}"
                                f" that also name the kept group")
                        detail = (
                            f"{'; '.join(parts)}. Only Waveform Sequence "
                            f"item 0 is kept; a reference to a "
                            f"discarded item would name an item the "
                            f"exported file does not carry, and ordinals "
                            f"are positional so the survivors are never "
                            f"renumbered.")
                        logger.warning(f"{inst.sop_instance_uid}: {detail}")
                        _owe(
                            action_type="DATA_LOSS",
                            entity_uid=inst.sop_instance_uid,
                            details=detail,
                            loss_scope=LOSS_SCOPE_STANDARD)

                    # Persist nested pixel payloads to the sidecar.
                    #
                    # Same shape as the waveform block below, and its
                    # comment about calling `record_blob_ref` without
                    # `conn=` applies unchanged: this loop runs outside any
                    # open SqliteStore transaction.
                    #
                    # Written here, once, at ingest. Nothing in the pipeline
                    # mutates an icon -- remediation edits `attributes`,
                    # redaction touches the top-level array, anonymize
                    # touches neither -- so `save_all` re-emits the *row*
                    # (which is what makes the reference follow a
                    # `regenerate_uid()`) and never re-appends the frame.
                    nested_tables = {
                        (t_path, t_tag): (t_vr, t_counted, t_kind)
                        for t_path, t_tag, t_vr, t_counted, t_kind
                        in meta.get('nested_offset_table', ())}
                    nested_high = {
                        (h_path, h_tag): (h_vr, h_facts)
                        for h_path, h_tag, h_vr, h_facts
                        in meta.get('nested_high_bit', ())}
                    nested_beyond = {
                        (p_path, p_tag): (p_vr, p_facts)
                        for p_path, p_tag, p_vr, p_facts
                        in meta.get('nested_beyond_precision', ())}
                    nested_precision = {
                        (p_path, p_tag): (p_vr, p_facts)
                        for p_path, p_tag, p_vr, p_facts
                        in meta.get('nested_precision', ())}
                    for n_path, n_tag, n_vr, n_raw, n_hash in meta.get(
                            'nested_pixels', ()):
                        if not sidecar_manager:
                            # No sidecar to write to, so the bytes are not
                            # carried after all and the loss row is owed.
                            # Above the reporting loop below, deliberately:
                            # that loop is what files it, and this is the
                            # last point at which the answer can still
                            # change. Reached by the callers that pass a
                            # bare DicomStore and no sidecar.
                            meta.setdefault(
                                'dropped_private_binary', []).append(
                                    (n_tag, n_vr, n_path))
                            continue
                        # The frames `_decode_nested_pixels` dropped because
                        # the item's offset table named more than it
                        # declares. Here, below the no-sidecar
                        # branch, so only an icon that is actually carried
                        # claims "kept the first N". STANDARD, not the
                        # top level's SIGNAL: an icon is a derived
                        # thumbnail, every other icon loss is STANDARD, and
                        # truncating one must not grade worse than losing
                        # it whole.
                        n_table = nested_tables.get((n_path, n_tag))
                        if n_table is not None:
                            t_vr, t_counted, _t_kind = n_table
                            detail = (
                                f"{_nested_row_prefix(n_tag, t_vr, n_path)}"
                                f"{frame_count_mismatch_words(t_counted)}. "
                                f"Kept the first {t_counted[1]} and "
                                f"discarded {t_counted[0] - t_counted[1]}.")
                            logger.warning(f"{inst.sop_instance_uid}: {detail}")
                            _owe(
                                action_type="DATA_LOSS",
                                entity_uid=inst.sop_instance_uid,
                                details=detail,
                                loss_scope=LOSS_SCOPE_STANDARD)
                        # The top level's HighBit row, for a carried icon.
                        # Below the no-sidecar branch for the
                        # offset-table row's reason: only an icon that is
                        # carried has a decode to describe. The words are
                        # the top level's, tail included, and it is true
                        # here because `_write_back_nested_pixels` writes an
                        # icon's HighBit as BitsStored - 1 too.
                        n_high = nested_high.get((n_path, n_tag))
                        if n_high is not None:
                            h_vr, h_facts = n_high
                            _record_high_bit(
                                inst.sop_instance_uid,
                                f"{_nested_row_prefix(n_tag, h_vr, n_path)}"
                                f"{_high_bit_words(h_facts)}")
                        # And the precision row, on the same terms:
                        # true here because `_write_back_nested_pixels`
                        # writes an icon's BitsStored from its samples.
                        n_wider = nested_precision.get((n_path, n_tag))
                        if n_wider is not None:
                            w_vr, w_facts = n_wider
                            _record_precision(
                                inst.sop_instance_uid,
                                f"{_nested_row_prefix(n_tag, w_vr, n_path)}"
                                f"{_precision_words(w_facts)}")
                        # And the over-precision row, on the same
                        # terms: the icon is read as decoded and written
                        # back as read, so the sentence is true here too.
                        n_beyond = nested_beyond.get((n_path, n_tag))
                        if n_beyond is not None:
                            b_vr, b_facts = n_beyond
                            _record_beyond_precision(
                                inst.sop_instance_uid,
                                f"{_nested_row_prefix(n_tag, b_vr, n_path)}"
                                f"{_beyond_precision_words(b_facts)}")
                        kind = serialize_blob_kind('pixels', n_path, n_tag)
                        # Site 2 of six: append and row commit under
                        # one hold, per icon, for the reason at site 1.
                        with gate():
                            n_off, n_len = sidecar_manager.write_frame(
                                n_raw, 'zlib')
                            if store_backend is not None:
                                store_backend.record_blob_ref(
                                    inst.sop_instance_uid, kind, n_off, n_len,
                                    n_hash, 'zlib')
                        # The provenance geometry, captured from the item
                        # these bytes came out of. `_write_back_nested_
                        # pixels` compares it against whatever sits at this
                        # path when the export resolves it; see
                        # `NestedPixelRef`.
                        n_item = resolve_item_path(inst, n_path)
                        inst._nested_pixel_refs[(n_path, n_tag)] = \
                            NestedPixelRef(
                                sidecar_manager.filepath, n_off, n_len,
                                'zlib', n_hash,
                                nested_item_geometry(n_item.attributes)
                                if n_item is not None else None)

                    # Private binary elements never reached the graph, so
                    # `remove_private_tags=False` could not have kept
                    # them. Same reasoning as the block above: a loss the
                    # caller cannot see is indistinguishable from a file
                    # that never carried the tag.
                    #
                    # The key says `private`, but the list also carries
                    # standard elements, which is why the message is chosen
                    # per tag. Saying "Private tag 6000,3000" on a row the
                    # report scopes STANDARD invites the reader to
                    # distrust whichever half they check second.
                    # A nested item whose offset table names fewer frames
                    # than it declares: not carried, and not in
                    # `dropped_private_binary` either, so it gets this
                    # row and only this one -- the generic one below
                    # would call it "unrouted", which is not why.
                    for t_path, t_tag, t_vr, t_counted, t_kind in meta.get(
                            'nested_offset_table', ()):
                        if t_kind != "fewer":
                            continue
                        detail = (
                            f"Standard tag {t_tag} ({t_vr}) at "
                            f"{_item_path_words(t_path)} was not ingested: "
                            f"{frame_count_mismatch_words(t_counted)}, so "
                            f"there is no frame to keep for the ones the "
                            f"table does not name, and it is not in the "
                            f"exported file.")
                        logger.warning(f"{inst.sop_instance_uid}: {detail}")
                        _owe(
                            action_type="DATA_LOSS",
                            entity_uid=inst.sop_instance_uid,
                            details=detail,
                            loss_scope=LOSS_SCOPE_STANDARD)

                    for entry in meta.get('dropped_private_binary', ()):
                        # `(tag, vr)` from `populate_attrs`; `(tag, vr,
                        # path)` for a nested pixel element
                        # `_decode_nested_pixels` did not carry, so the row
                        # names the item it was in (#1082).
                        tag, vr = entry[0], entry[1]
                        at = entry[2] if len(entry) > 2 else None
                        scope = loss_scope_for_tag(tag)
                        # Two reason clauses, because two rules drop:
                        # group 7fe0 is excluded wholesale (unrouted pixel
                        # elements -- an icon's nested Pixel Data, a float
                        # element beside real Pixel Data), while everything
                        # else is dropped only for exceeding the retention
                        # threshold. One sentence covering both would be
                        # false for one of them.
                        if tag.startswith("7fe0"):
                            reason = ("unrouted pixel elements are not "
                                      "held in the object graph")
                        else:
                            reason = (f"its value exceeds the "
                                      f"{_retention_limit_for(tag)}-byte "
                                      f"retention threshold, so it is not "
                                      f"held in the object graph")
                        if scope == LOSS_SCOPE_PRIVATE:
                            detail = (f"Private tag {tag} ({vr}) was not "
                                      f"ingested; {reason}, and it cannot "
                                      f"be exported even with "
                                      f"remove_private_tags=False.")
                        elif at:
                            # An Icon Image Sequence item without its
                            # pixels is not exported at all
                            # (`_drop_icons_without_pixels`), so the row
                            # says the item goes; any other item stays,
                            # without the element.
                            gone = ("the item is" if at[-1][0] == ICON_IMAGE_SEQUENCE
                                    else "it is")
                            detail = (f"Standard tag {tag} ({vr}) at "
                                      f"{_item_path_words(at)} was not "
                                      f"ingested; {reason}, so {gone} not "
                                      f"in the exported file.")
                        else:
                            detail = (f"Standard tag {tag} ({vr}) was not "
                                      f"ingested; {reason}, so it is "
                                      f"not in the exported file.")
                        logger.warning(f"{inst.sop_instance_uid}: {detail}")
                        _owe(
                            action_type="DATA_LOSS",
                            entity_uid=inst.sop_instance_uid,
                            details=detail,
                            loss_scope=scope)

                    # Retained, not lost -- and that is exactly why this
                    # is not a DATA_LOSS row. The bytes are whole in the
                    # object graph; what is missing is any assurance
                    # about what is inside them. Section 3.1 of the
                    # compliance report is headed "present in the source
                    # and not in the exported data", so filing this
                    # there would make that header false.
                    #
                    # This row says what ingest knows and stops there. Do
                    # not say the bytes were exported, which ingest cannot
                    # know: the default `remove_private_tags=True` deletes
                    # the element during `anonymize()`. `generate_report`
                    # resolves that against the graph; `element_tag` is
                    # what it resolves. The log line is a rendering of
                    # this row, which is what carries the fact.
                    #
                    # No `loss_scope`: the column grades losses, and
                    # this is not one.
                    for tag, nbytes in meta.get(
                            'unscanned_private_sequences', ()):
                        detail = (f"Private tag {tag} holds {nbytes} bytes "
                                  f"that begin with the item tag "
                                  f"(FFFE,E000) but do not parse as an "
                                  f"implicit-VR sequence. It was ingested "
                                  f"verbatim; the PHI scan could not open "
                                  f"it.")
                        logger.warning(f"{inst.sop_instance_uid}: {detail}")
                        _owe(
                            action_type="SCAN_GAP",
                            entity_uid=inst.sop_instance_uid,
                            details=detail,
                            element_tag=tag)

                    # A binary value read from a big-endian source that
                    # the graph could not bring to little-endian whole:
                    # the words were converted and this says what
                    # was not. WARNING, not DATA_LOSS -- every byte is
                    # carried; what is uncertain is their order.
                    for entry in meta.get('big_endian_unconverted', ()):
                        _record_byte_order(inst.sop_instance_uid,
                                           _byte_order_words(*entry))

                    # A `US or SS` value an Implicit VR source left to the
                    # unsigned default, where a signed reading differs
                    # (#700, owner ruling Q6). WARNING: the bytes are
                    # carried whole, and its Explicit VR twin draws the
                    # export's row for the same value.
                    for entry in meta.get('ambiguous_unsigned', ()):
                        _record_ambiguous_unsigned(
                            inst.sop_instance_uid,
                            _ambiguous_unsigned_words(*entry))

                    # Persist Waveform Samples to Sidecar
                    #
                    # Site 3 of six: append and row commit under one
                    # hold, for the reason at site 1.
                    if w_bytes and sidecar_manager:
                        with gate():
                            w_off, w_len = sidecar_manager.write_frame(
                                w_bytes, 'zlib')
                            # Unlike pixels, waveform offsets have no
                            # column on `instances`, so the blob table is
                            # their only record. Skipping this makes
                            # compaction reclaim them.
                            #
                            # Called without `conn=`: this loop runs
                            # outside any open SqliteStore transaction, so
                            # record_blob_ref is free to open (and commit)
                            # its own connection here -- under the gate,
                            # which is the one lock held across a sqlite
                            # write on purpose.
                            if store_backend is not None:
                                store_backend.record_blob_ref(
                                    inst.sop_instance_uid, 'waveform',
                                    w_off, w_len, w_hash, 'zlib')
                        inst._waveform_hash = w_hash
                        inst._waveform_loader = SidecarWaveformLoader(
                            sidecar_manager.filepath, w_off, w_len, 'zlib',
                            instance=inst, waveform_hash=w_hash)

                    # Linkage, in three steps (#995, #997). Step 1
                    # prepares: every key, object and row the link needs,
                    # and everything here that can raise. Step 2 queues the
                    # rows. Step 3 changes the graph and nothing else. A
                    # raise in step 1 or 2 refuses the file with nothing of
                    # it in the graph (`Linkage Failed`, below); rows queued
                    # before a raise in step 2 stay, which is the side that
                    # costs a PASS. Keep any new call that can raise above
                    # step 3: one between two of its mutations would refuse
                    # a file part-linked, which the end-of-ingest save then
                    # stores.
                    #
                    # Step 1: prepare.
                    pid = meta['pid']
                    sid = _held_under(study_map, meta['sid'], uid_secret,
                                      uid_roots)
                    ser_id = _held_under(series_map, meta['ser_id'],
                                         uid_secret, uid_roots)

                    # Patient, after the study is looked up: a file
                    # with no Patient ID joins the patient holding its
                    # study, and a file with one never creates an empty
                    # patient beside a study someone else already holds
                    # for it. See `_plan_patient_link`.
                    study = study_map.get(sid)
                    plan = _plan_patient_link(
                        patient_map, meta,
                        study_owner.get(sid) if study else None)
                    new_patient = (Patient(pid, meta['pname'])
                                   if plan.kind == "new" else None)

                    # Study
                    new_study = None
                    if not study:
                        # A date we cannot read is a date we do not have.
                        # Substituting one here is indistinguishable
                        # downstream from a date that was recorded.
                        sdate = None
                        if meta['sdate']:
                            try:
                                sdate = datetime.strptime(
                                    meta['sdate'], "%Y%m%d").date()
                            except (ValueError, TypeError):
                                logger.warning(
                                    f"Study {sid} has an unreadable Study "
                                    f"Date ({meta['sdate']!r}); it will be "
                                    "treated as absent rather than guessed.")
                        new_study = Study(sid, sdate)

                    # Series
                    series = series_map.get(ser_id)
                    new_series = None
                    if not series:
                        new_series = Series(ser_id, meta['modality'],
                                            meta['series_num'])
                        # The "is this equipment?" rule lives on
                        # `Equipment.from_parts`, shared with both store
                        # hydration routes and the builder.
                        new_series.equipment = Equipment.from_parts(
                            meta['man'], meta['model'], meta['dev_sn'])

                    # The linkage's own rows, last of the file's rows.
                    owed.extend(_linkage_rows(
                        inst.sop_instance_uid, meta,
                        plan.linked_under_id_less))

                    # Step 2: queue the file's rows. Before the link, not
                    # after: `save()` stores the whole graph, so a Ctrl-C
                    # after the link would otherwise let the save after a
                    # raised ingest (#666) store this instance without the
                    # rows that bar its PASS. The window left is a row for
                    # a file the store does not hold, the safe side.
                    if store_backend is not None:
                        for row in owed:
                            store_backend.log_audit(**row)
                    owed.clear()

                    # Step 3: link. Graph mutation only.
                    pat = _apply_patient_link(store, patient_map, study_owner,
                                              plan, pid, new_patient)
                    if meta['no_patient_id']:
                        id_less_files += 1
                    if new_study is not None:
                        study = new_study
                        pat.studies.append(study)
                        study_map[sid] = study
                        study_owner[sid] = pat
                    if new_series is not None:
                        series = new_series
                        study.series.append(series)
                        series_map[ser_id] = series

                    # Instance
                    series.instances.append(inst)
                    # Only once linked: a result whose linkage raised
                    # above is a failure, and must not hold the UID
                    # against a later file that could have been kept.
                    held[inst.sop_instance_uid] = inst
                    count += 1
                    if on_linked is not None:
                        on_linked()
                except Exception as e:
                    # A parent-side failure is the same failure to the
                    # caller as a worker-side one: the file is not in the
                    # store. It takes the same route.
                    _record_failure(inst.file_path or '<unknown>',
                                    f"Linkage Failed: {describe_exception(e)}")

        logger.info(f"Successfully ingested {count} instances.")
        if id_less_files:
            # A count, never an audit row: Patient ID is Type 2 and empty
            # is legal, so an ID-less file is not a failure.
            logger.info(
                f"{id_less_files} file(s) carried no Patient ID; each of "
                "their studies was made its own patient.")
        if failures:
            logger.warning(
                f"Rejected {len(failures)} file(s) at ingest; each has an "
                "ERROR audit row naming the file and the reason.")
        if declined_superseded:
            logger.warning(
                f"Declined {declined_superseded} file(s) whose SOP Instance "
                "UID is the identity an instance already in this session held "
                "before this store replaced it; see the compliance report.")
        if declined_duplicate:
            logger.warning(
                f"Declined {declined_duplicate} file(s) whose SOP Instance "
                "UID an instance in this session already holds; each has a "
                "WARNING audit row naming both files.")
        if declined_shared_study:
            logger.warning(
                f"Declined {declined_shared_study} file(s) whose Study "
                "Instance UID a patient with a different Patient ID already "
                "holds; each has a WARNING audit row naming the file.")

        return IngestSummary(
            ingested=count, failures=failures,
            declined=(declined_superseded + declined_duplicate
                      + declined_shared_study),
            skipped=skipped_count, hidden=hidden)


#: The refusal every door raises for a `compression` it cannot write.
#: One constant because the CHANGELOG quotes it.
_COMPRESSION_REFUSAL = (
    "compression must be None (Explicit VR Little Endian) or 'j2k' "
    "(JPEG 2000 Lossless); got {!r}")


def _compresses(compression) -> bool:
    """Does this `compression` encode the pixels? The one spelling.

    Args:
        compression: The caller's `compression` argument.

    Returns:
        bool: True for `"j2k"`, False for None.

    Raises:
        ValueError: For anything else, `""`, `False`, `0` and other
            spellings of a codec (`"rle"`, `"J2K"`) included.
    """
    # Every reader of `compression` asks this -- `ExportContext`'s
    # construction, `write_tree`'s entry, the export worker and
    # `_finalize_dataset` -- so none can ask it another way: a truthiness
    # test or an `== "j2k"` comparison lets `"rle"` or `"J2K"` skip both
    # the raw write and the encoder and deliver an image with no Pixel Data
    # as `ok`. A refusal rather than a native fallback: a caller who typed
    # a codec name asked for a file this exporter does not write.
    if compression is None:
        return False
    if isinstance(compression, str) and compression == "j2k":
        return True
    raise ValueError(_COMPRESSION_REFUSAL.format(compression))


@dataclass(frozen=True)
class DeidMarkers:
    """What `session.export()` stamps on one instance's file to say how it
    was de-identified, decided in the parent and carried here.

    Each field is independent, and None or False means "do not stamp
    this element" -- the configuration names it with a rule (the user
    decides it), or, for the temporal one, the file's dates do not
    determine it. A whole `DeidMarkers` exists only for an instance whose
    patient, study and self read REMEDIATED or CLEARED under one policy
    the export accepts (`Session._deid_marker_policy`); otherwise the
    context carries None and the worker writes nothing.

    Attributes:
        identity_removed: Write Patient Identity Removed `(0012,0062)`
            `YES`, replacing a source `NO`.
        method_value: Append this value to De-identification Method
            `(0012,0063)`, after the source's, unless it is already last.
        temporal: Longitudinal Temporal Information Modified `(0028,0303)`,
            `REMOVED` or `MODIFIED`, replacing the source's.
        withdraw_unmodified: Do not carry a source's `(0028,0303)
            UNMODIFIED` into the file: this store took a date out of it
            and shifted none (#1011). Nothing is written in its place, and
            any other source value stays. Only ever set with `temporal`
            None.
        option_codes: De-identification Method Code Sequence
            `(0012,0064)`: one item per `(code value, coding scheme, code
            meaning)` of a PS3.15 option the policy applies whole (#1135).
            When not empty the source's items are replaced; when empty
            they pass through (owner ruling Q10 A on X13).
    """
    # Decided in the parent because the worker cannot: the statuses and
    # policies it rests on are not on the lightweight copy a process
    # worker receives.
    identity_removed: bool = False
    method_value: Optional[str] = None
    temporal: Optional[str] = None
    withdraw_unmodified: bool = False
    option_codes: Tuple[Tuple[str, str, str], ...] = ()


def _write_deid_markers(ds, markers: Optional[DeidMarkers]) -> None:
    """Stamp `markers` onto the dataset being written.

    Called after every merge, the owner stamps included, so what is
    stamped is what the file says last. `write_tree()` never reaches this:
    its contexts carry None.

    Another tool's De-identification Method values are kept, in order,
    duplicates and all. This step's value is appended unless the last
    value already is it, so re-exporting a re-ingested export under the
    same policy and release is idempotent; a different policy or release
    appends, which is PS3.3's "successive de-identification steps".
    Patient Identity Removed is not written when `ds` says Burned In
    Annotation `YES`. Under `markers.withdraw_unmodified`, a `(0028,0303)`
    that says `UNMODIFIED` is deleted from `ds` and nothing is written
    there.

    Args:
        ds: The pydicom dataset being written; edited in place.
        markers (Optional[DeidMarkers]): What to stamp, or None to stamp
            nothing.
    """
    if markers is None:
        return
    # YES is held back from a file that says Burned In Annotation
    # `(0028,0301) YES`: PS3.3
    # C.7.1.1's YES covers the Pixel Data too, Isocenter does not read the
    # pixels, and this file declares text drawn into them. Held back means
    # not written, so a source's own `(0012,0062)` stays as it was. Read
    # from `ds`, because the file's value is the one that must not
    # contradict YES; `redact()` writes `NO` on the pixels it clears. Case
    # is ignored, as the scaffold's burned-in warning ignores it: `yes` is
    # no valid CS, but the scanner meant it.
    burned_in = ds.get(0x00280301)
    declares_burned_in = (burned_in is not None
                          and str(burned_in.value).upper() == "YES")
    if markers.identity_removed and not declares_burned_in:
        ds.add_new(0x00120062, "CS", "YES")
    if markers.method_value:
        held = ds.get(0x00120063)
        values = []
        if held is not None and held.value not in (None, ""):
            raw = held.value
            values = ([str(v) for v in raw]
                      if isinstance(raw, (list, tuple, MultiValue)) else [str(raw)])
        if not values or values[-1] != markers.method_value:
            values.append(markers.method_value)
        ds.add_new(0x00120063, "LO", values)
    if markers.option_codes:
        # Replaced whole: a source's own codes speak for a step this store
        # did not take (owner ruling Q10 A on X13). Never `113100`: the
        # planner hands only option codes (Q8 B).
        items = []
        for value, scheme, meaning in markers.option_codes:
            item = pydicom.Dataset()
            item.add_new(0x00080100, "SH", value)
            item.add_new(0x00080102, "SH", scheme)
            item.add_new(0x00080104, "LO", meaning)
            items.append(item)
        ds.add_new(0x00120064, "SQ", Sequence(items))
    if markers.temporal:
        ds.add_new(0x00280303, "CS", markers.temporal)
    elif markers.withdraw_unmodified:
        # Only the one value, whoever wrote it: `MODIFIED` and `REMOVED`
        # are a source's claims about an earlier step, and stay. Case and
        # padding are ignored for the reason Burned In Annotation's are
        # above. Two values are not the enumerated value: `str()` of them
        # is no `UNMODIFIED`, and they are left as written. No row and no
        # note: no marker has ever written either.
        held = ds.get(0x00280303)
        if held is not None \
                and str(held.value).strip().upper() == "UNMODIFIED":
            del ds[0x00280303]


@dataclass
class ExportContext:
    """One instance to write, and how.

    Raises:
        ValueError: On construction, when `compression` is neither None
            nor `'j2k'`.
    """
    instance: Instance
    output_path: str
    patient_attributes: Dict[str, Any]
    study_attributes: Dict[str, Any]
    series_attributes: Dict[str, Any]
    pixel_array: Optional[Any] = None  # Numpy array or None
    compression: Optional[str] = None  # 'j2k' or None
    # Zero-Copy Sidecar Support
    sidecar_path: Optional[str] = None
    pixel_offset: Optional[int] = None
    pixel_length: Optional[int] = None
    pixel_alg: Optional[str] = None
    redaction_zones: List[Tuple] = field(default_factory=list)
    #: Drop every nested icon that is **not** the carrier's own depth-1
    #: Icon Image Sequence item. Store-wide, because such an
    #: icon may thumbnail a different, redacted SOP instance whose UID
    #: redaction regenerated: computed ONCE per export run by the
    #: context builder -- see `redaction_in_effect` for why a per-instance
    #: condition fails open for it. The carrier's own icon is gated per
    #: instance in the worker instead (`_is_own_icon_path`). Both context
    #: builders set it; a builder that forgets ships thumbnails of
    #: redacted frames.
    drop_foreign_icons: bool = False
    #: Re-read the written file, compare its descriptors and decode and
    #: compare every sample before delivering it. Off by
    #: default: it costs a second parse and a full decode per instance.
    #: Carried here because the check runs in the worker -- the
    #: file is local to it and the cost parallelizes.
    verify_readback: bool = False
    #: The de-identification markers to stamp, decided by
    #: `session.export()`'s plan. None writes none: `write_tree()`'s
    #: builder never sets it, and neither does the plan for an instance
    #: whose policy was not applied in full.
    deid_markers: Optional[DeidMarkers] = None
    #: The source's Modality, `Series.modality` as ingested (#869), for
    #: two readers and never merged into the file: the worker's "Pixels
    #: missing for Image Modality" guard, and, in the parent,
    #: `export(check_burned_in=True)`'s `burned_in_text` scope check
    #: under `scope: modalities` (#1121), which reads it here so no
    #: `Series` rides a context to a worker. The guard must not read the
    #: Modality the file will carry, because a configuration's rule sets
    #: that one: an EMPTY or a REPLACE with a non-image code let a CT
    #: Image Storage instance with unreachable pixels be written with no
    #: Pixel Data (review of #873). Both context builders set it. None,
    #: for a context built by hand, falls back to the written value.
    source_modality: Optional[str] = None
    #: Why this instance is not to be written, when the door that built
    #: the context refused to name its file (`export_output_path`); then
    #: `output_path` is `""`. The worker raises it before anything else,
    #: so the refusal is reported as every failed write is. Both context
    #: builders set it. None, the default, is an instance to write.
    refusal: Optional[BaseException] = None
    #: This context's index in its plan, copied onto the worker's
    #: `ExportOutcome` so that `export_batch` can put the results back in
    #: plan order (#999), whatever order the workers finished in. Used for
    #: that and for nothing else. Both context builders set it. None, for a
    #: context built by hand, sorts after every planned one.
    position: Optional[int] = None
    #: The plugin class whose `write` this instance goes to, instead of
    #: the DICOM serializer (#783). A class, never an instance, so that
    #: nothing a plugin holds rides the pipe; the worker imports it by
    #: module and name. None, the default, writes DICOM. Never the
    #: session: the project secret must not cross a process boundary.
    writer: Optional[type] = None
    #: The plugin's own options, as the caller passed them.
    writer_options: Dict[str, Any] = field(default_factory=dict)
    #: The export folder `export()` was given, for the plugin's `write`.
    export_folder: Optional[str] = None
    #: `export_folder_names(patient, study, series)`, for `ExportItem`.
    #: `Session._build_export_plan` sets it.
    folder_names: Optional[Tuple[str, str, str]] = None
    #: `exported_patient_id(patient)`, for `ExportItem`: never the
    #: synthetic key (#584). `Session._build_export_plan` sets it.
    exported_patient_id: Optional[str] = None

    def __post_init__(self):
        # The worker asks again: a dataclass can be edited after this runs.
        _compresses(self.compression)


@dataclass(frozen=True)
class ExportItem:
    """What a plugin's `write()` is told about its instance (#783).

    Handed beside the dataset, once per instance, in the export worker.

    Attributes:
        sop_instance_uid (str): The SOP Instance UID the dataset carries,
            as `export()` names a DICOM file by it. One that cannot name a
            file is refused before `write()` is called.
        folder_names (Tuple[str, str, str]): The `Subject`, `Study` and
            `Series` folder names that both built-in formats write under
            (`export_folder_names`).
        patient_id (str): The Patient ID the export carries: `''` for a
            subject with none, never Isocenter's internal key for it.
    """
    sop_instance_uid: str
    folder_names: Tuple[str, str, str]
    patient_id: str


@dataclass
class ExportOutcome:
    """What one worker has to tell the parent about one instance.

    A *partial* success -- a file that was written and is missing
    something the caller asked for -- has `ok=True` and its losses in
    `losses`. A failed write has `ok=False` and the exception in `error`.
    Call sites still have to filter for a bare `Exception` in the results,
    because both export dispatches pass `yield_exceptions=True` and so
    receive a lost worker as a value.
    """
    # `error` lives here rather than being returned bare so the worker has
    # one return shape, and a site that forgets the `Exception` filter
    # does not get an `AttributeError` on the failure path.
    ok: bool
    output_path: str
    sop_instance_uid: Optional[str] = None
    #: `(scope, detail)` per lost element, where scope is one of
    #: `LOSS_SCOPE_PRIVATE` / `LOSS_SCOPE_STANDARD`. The scope travels
    #: with the message rather than being worked out by the parent
    #: because only the worker still has the tag; by the time
    #: `_report_export_losses` sees this, the tag is prose.
    losses: List[Tuple[str, str]] = field(default_factory=list)
    #: One sentence per descriptor the worker corrected on the way out,
    #: for the parent to log at INFO: for example, a declared BitsStored
    #: the values do not fit. Carried here rather than logged by the
    #: worker, because the worker is usually a spawned process whose
    #: `isocenter` logger has no handler -- `session.export()` always
    #: spawns them, and `write_tree()` does by default on a GIL build --
    #: so a line logged there reaches no one. Not a loss: nothing was
    #: dropped and the file is correct, so it takes no audit row and
    #: does not move the grade.
    corrections: List[str] = field(default_factory=list)
    #: One sentence per claim in the source's own header that the file
    #: just written could not honour, for the parent to log at WARNING
    #: *and audit*. Two sources: a Photometric Interpretation the written
    #: transfer syntax does not admit, and an ambiguous value
    #: representation whose decider the source omits or contradicts
    #: (`_ambiguous_vr_warning`). The distinction from `corrections` is
    #: not cosmetic -- `corrections` is a fact about this library (an
    #: exact, value-preserving rewrite of our own making: INFO, no row,
    #: grade unchanged), and a warning is a fact about the user's data (a
    #: `WARNING` row, which reaches the compliance report's Exceptions &
    #: Errors section and grades the run REVIEW_REQUIRED).
    #: Collapsing them would make a gap in what this library can write
    #: read as a defect in the user's dataset, and a malformed source
    #: read as a shortcoming of ours.
    warnings: List[str] = field(default_factory=list)
    error: Optional[BaseException] = None
    #: The `ExportContext.position` of the context this answers (#999).
    #: Every return of the worker sets it, the refusal raised first and the
    #: failure arm included, because the parent orders the results by it.
    position: Optional[int] = None
    #: True when the worker called a plugin's `write()` with this
    #: instance's dataset (#783), whatever `write()` then did: returned a
    #: path, returned None, or raised. The recoverable-identity disclosure
    #: counts every such instance as delivered (owner ruling Q-A), because
    #: Isocenter cannot tell what a plugin kept of what it was handed.
    handed: bool = False


@dataclass
class ExportSummary:
    """What `export(format="dicom")` wrote, and what it did not.

    The three lists are in plan order (#999): the store's patient, study,
    series and instance order, which is the order of the output tree. A
    failure from a worker that died before it named its instance (keyed
    `UNKNOWN`) comes after every named one.

    Attributes:
        written_uids (List[str]): The SOP Instance UID of each instance
            that reached disk, and nothing else, in plan order. An instance with no UID is
            not written and is in `failures`. An instance whose UID cannot
            name a file (`export_file_name`) is in `failures` too, under
            that UID. When the volume resolves two file names to one file,
            one instance's write replaces the other's file (#1020). From
            `session.export()`, the instance whose file was replaced is in
            `failures` too, and the instance that the file holds is here.
        failures (List[Tuple[str, str]]): `(entity_uid, details)` per
            instance that did not reach disk, each with an audit row, in
            plan order. The instances of one replaced file share one row,
            which names them all; each is listed at its own place.
        withheld (List[str]): The SOP Instance UID of each instance that
            the export withheld on purpose, as held, in plan order (since
            1.1, #572): by the pre-export scan (`check_burned_in=True`), by
            the `burned_in_text` policy, or because `redact()` could not
            redact it while a configured zone covers it. Each has its own
            `WARNING` row, which says why. An instance outside `subset` or
            `patient_ids` was not asked for and is not here. No UID here is
            in `written_uids` or `failures`.
        written (int): Files that reached disk, counted over distinct
            UIDs. Two instances that share a UID write one file.
        failed (int): `len(failures)`.
    """
    # UIDs rather than a count: the count is derivable from them and the
    # identities are not, and the disclosure has to say which files went
    # out.
    #: SOP Instance UID of each instance that reached disk, and nothing else, in
    #: plan order. A write needs the UID for its file meta, so an instance without
    #: one fails and is in `failures`, keyed UNKNOWN. It is never an output path,
    #: which names the Patient ID.
    written_uids: List[str] = field(default_factory=list)
    #: `(entity_uid, details)` per instance that did not reach disk, in plan
    #: order, already audited by `_report_export_failures`.
    failures: List[Tuple[str, str]] = field(default_factory=list)
    #: SOP Instance UID of each instance the export withheld on purpose, in
    #: plan order, from all three gates (#572). Last, so a summary built
    #: with two positional arguments keeps its meaning.
    withheld: List[str] = field(default_factory=list)
    # The plan position of each entry of `failures`, kept beside it so
    # that `Session._report_export_collisions` can insert a loser at its
    # own place rather than append it (#999). None for a worker that died
    # before it named its instance. Private: not a field a caller reads,
    # and `repr`/`==` leave it out.
    _failure_positions: List[Optional[int]] = field(
        default_factory=list, repr=False, compare=False)
    # For a plugin export (#783): the path each written instance's
    # `write()` returned, by plan position, so the collision report and
    # the disclosure read the plugin's files; and the UID of each instance
    # whose `write()` returned None, which is neither written nor failed.
    _paths_by_position: Dict[int, str] = field(
        default_factory=dict, repr=False, compare=False)
    _skipped: List[Optional[str]] = field(
        default_factory=list, repr=False, compare=False)
    # The UID of each instance whose dataset a plugin's `write()` was
    # handed (`ExportOutcome.handed`), for the disclosure.
    _handed: List[Optional[str]] = field(
        default_factory=list, repr=False, compare=False)

    @property
    def written(self) -> int:
        """How many files reached disk.

        It counts the de-duplicated UIDs. Two instances that share a UID
        write one file, and the second write replaces the first.

        Returns:
            int: The number of distinct written UIDs.
        """
        return len(set(self.written_uids))

    @property
    def failed(self) -> int:
        """How many instances did not reach disk."""
        return len(self.failures)


#: The line Python's formatted traceback opens with. pydicom 3.0.2 writes
#: every element inside `tag_in_exception`, which re-raises a writer's
#: exception as the same class with the message `With tag (gggg,eeee) got
#: exception: <message>`, a newline, and the whole formatted traceback.
_TRACEBACK_OPENS = "Traceback (most recent call last):"


def _without_traceback(text: str) -> str:
    """`text` up to where a formatted Python traceback starts in it."""
    cut = text.find(_TRACEBACK_OPENS)
    return text if cut < 0 else text[:cut].rstrip()


def _export_failure_reason(exc: BaseException) -> str:
    """How an export worker's failure is spelled wherever it is recorded.

    The exception's class and its message, up to where a formatted Python
    traceback starts in it, with an `OSError` spelled by its `strerror`
    and no path (`NotADirectoryError: Not a directory`). Its cause is
    never appended (#1083, owner ruling Q1 of 2026-11-25).

    The export's `ERROR` row, `ExportError`'s message, the worker's
    console line and `write_tree()`'s `RuntimeError` are all spelled by
    this. Never raises.

    Args:
        exc (BaseException): The exception the worker caught, or the one
            a lost worker arrived as.

    Returns:
        str: The one-line reason, with no traceback, no cause and no
        `OSError` path in it.
    """
    # #1053. A traceback names every frame's file by its absolute path
    # (`.../site-packages/pydicom/tag.py`), so the install's location and
    # the home directory's name reached the audit trail, the compliance
    # report and `ExportError`. pydicom's writer puts one in the message
    # of every refusal it re-raises (`tag_in_exception`), hence the cut.
    #
    # **No cause, ever** (#1083). `__cause__` does not survive the pickle
    # that carries the exception out of a worker process, so the worker
    # (which spells the live exception for its console line) and the
    # parent (which spells the pickled one for the row) wrote two texts
    # for one failure: a truncated sidecar's console line ended `(caused
    # by RuntimeError: Integrity Error: ...)`, a repeat of its message.
    # Every chained raise measured in the export worker either quotes
    # its cause in its message (the pixel loader, `_verify_readback`'s
    # wrappers, pydicom's `tag_in_exception`) or chains the interpreter's
    # own words; none says a fact only in its cause.
    #
    # Here and not in `logger.describe_exception_without_paths`: that
    # helper spells ingest, scan and redaction reasons too, which keep
    # their `(caused by ...)` tail.
    #
    # Not covered: an exception that writes a path into its own message
    # with no traceback (`describe_exception_without_paths` says the
    # same of itself).
    return _without_traceback(_type_and_reason(exc))


def _ended(reason) -> str:
    """`reason` ending in one period: one added only when it has none."""
    # A reason that is a sentence already ends in one (a truncated
    # sidecar's `Expected 14, got 0.`), and `ExportError` wrote `.. See`
    # after it (#1083).
    text = str(reason)
    return text if text.endswith(".") else f"{text}."


class ExportError(RuntimeError):
    """The export delivered nothing.

    `session.export()` raises it when **zero of N planned** instances
    reached disk and at least one failed. This holds in both formats: the
    DICOM path, and `WfdbExporter.export`, where N is the waveform records
    attempted. The message says "instances" in both. A WFDB record is
    written from one waveform instance, and that instance's UID names its
    failure, as for DICOM. It is not raised on a partial export.

    One case leaves a file behind (#1020). In that case, every planned
    instance was written under file names that the volume resolved to one
    file, and that file could not be read back as any of them. No instance
    is reported as written, so this error is raised, and the folder holds
    that one file. The `ERROR` row keyed `MULTIPLE` says so.

    It is raised **last**, after every record that the run produces. So a
    caller who catches it still holds a correct graph, a complete audit
    trail and a compliance report that grades `REVIEW_REQUIRED`. The DICOM
    path raises after the collision report, the recoverable-identity
    disclosure, the delivery counters, the `EXPORT` audit row and `Done.`.
    The WFDB path has none of the first three. It raises after each
    record's `ERROR` or `DATA_LOSS` row and its own `EXPORT` row.

    `failures` is in plan order (#999), so the message's `First:` names the
    first planned instance that failed.

    It is a `RuntimeError` subclass, so `except RuntimeError` catches it.
    `write_tree` raises a bare `RuntimeError` instead, for "this
    serializer could not write".

    Args:
        failures (list): `(entity_uid, details)` per instance that failed.
            It is kept as `self.failures`.
        attempted (int): How many instances were planned. It is kept as
            `self.attempted`.
        folder (str, optional): The output folder, named in the message.
    """
    # Not on a partial export: two files out of three is a usable result,
    # and raising would discard the summary that says which two. Raised
    # last for the reason `_apply_redaction_rules` raises `RedactionError`
    # last. A subclass rather than a bare `RuntimeError`, because a bare
    # one would lose the failure list, the whole of what a caller can act
    # on; `write_tree`'s own raise stays bare because it describes a
    # different behaviour.

    def __init__(self, failures, attempted, folder=None):
        self.failures = list(failures)   # [(entity_uid, details)]
        self.attempted = attempted
        first = self.failures[0] if self.failures else ("UNKNOWN", "unknown")
        where = f" to {folder}" if folder else ""
        # The UID and the reason through `printable` (#1021, owner ruling
        # 2026-11-30), as the `ERROR` row and the console line are: a UID
        # holding ESC ran as an escape sequence in the terminal that
        # printed this message. `self.failures` keeps the UID as held: it
        # is the key a caller looks the instance up by. The reason is
        # already printable on the DICOM path; the `wfdb` path's is not.
        super().__init__(
            f"Export{where} wrote 0 of {attempted} planned instances; "
            f"{len(self.failures)} failed and none is reported as written. "
            f"First: {printable(str(first[0]))}: "
            f"{printable(_ended(first[1]))} See the audit log for "
            "the rest.")
        # "none is reported as written", where it said "nothing reached
        # disk" until #1020: instances whose file names the volume resolved
        # to one file, which then could not be read back as any of them,
        # are all failures while one file is in the folder. The exception
        # is not told which case it is, so it says what is true of both.


def _geometry_rewrite_note(geom, attributes) -> Optional[str]:
    """The sentence for each declared descriptor the array's geometry overrides (#736).

    Rows, Columns, SamplesPerPixel and NumberOfFrames as `attributes`
    declares them, held against `geom`; None when every one that is
    declared agrees.

    Args:
        geom (PixelGeometry): The one resolved geometry being written.
        attributes (dict): The instance's attributes.

    Returns:
        Optional[str]: One sentence naming every disagreeing descriptor
        in tag order, or None.
    """
    # Read by `declared_int`, as the PixelRepresentation note's is: nothing
    # declared is not a correction of anything. That is the whole rule for
    # NumberOfFrames too, which the write below adds to a multi-frame file
    # that never declared one. Do not compare an absent one with 1.
    rewritten = [
        (keyword, declared, written)
        for keyword, tag, written in (
            ("SamplesPerPixel", "0028,0002", geom.samples),
            ("NumberOfFrames", "0028,0008", geom.frames),
            ("Rows", "0028,0010", geom.rows),
            ("Columns", "0028,0011", geom.cols))
        for declared in (declared_int(attributes, tag),)
        if declared is not None and declared != written]
    if not rewritten:
        return None

    def listed(pairs):
        words = [f"{keyword} {value}" for keyword, value in pairs]
        return (words[0] if len(words) == 1
                else f"{', '.join(words[:-1])} and {words[-1]}")

    return (
        f"{listed((k, d) for k, d, _ in rewritten)} "
        f"{'does' if len(rewritten) == 1 else 'do'} not describe the array, "
        f"which holds {geom.frames} frame{'' if geom.frames == 1 else 's'} "
        f"of {geom.rows} x {geom.cols} at {geom.samples} "
        f"sample{'' if geom.samples == 1 else 's'} per pixel; written with "
        f"{listed((k, w) for k, _, w in rewritten)}, the array's own")


def _write_pixel_geometry(ds, geom, attributes, *, float_element: bool,
                          syntax_uid: str, warnings=None,
                          remedy: Optional[str] = None,
                          corrections=None) -> None:
    """Write the descriptors that describe the pixel element just written.

    Writes `Rows`, `Columns`, `SamplesPerPixel`, `NumberOfFrames` (when
    there is more than one frame or a frame count was declared) and, at
    three or more samples, `PlanarConfiguration` 0, from `geom`, and
    `PhotometricInterpretation` resolved from the declaration and the
    sample count, over whatever `_merge` already put on `ds`. Both pixel
    branches of the worker call this.
    `BitsAllocated` is not written here; each branch writes its own.

    Args:
        ds (Dataset): The dataset being written; edited in place.
        geom (PixelGeometry): The one resolved geometry.
        attributes (dict): The instance's attributes, read only to decide
            whether a frame count was declared and for the photometric
            fallback. Pass the worker's copy with (0028,0004) spelled as
            a Code String (`_label_as_written`), so the fallback cannot
            write a raw spelling back over the corrected one.
        float_element (bool): Whether the pixel element just written was
            (7fe0,0008) or (7fe0,0009). Keyword-only, no default.
        syntax_uid (str): The transfer syntax UID the file is being
            written under, which the label is judged against.
            Keyword-only, no default.
        warnings (list): Where a sentence goes for a label the syntax
            does not admit, for the parent to log and audit. `None`
            means the caller does not collect them.
        remedy (Optional[str]): A remedy that replaces the table's in that
            sentence, for a door where the table's is false: the #771
            fallback passes `_PHOTOMETRIC_J2K_FALLBACK`. None keeps the
            table's.
        corrections (list): Where the note goes for each declared Rows,
            Columns, SamplesPerPixel or NumberOfFrames this write
            overrides (#736), and for a Planar Configuration of 0 that was
            inferred at ingest (`PLANAR_INFERRED_ATTR`, #1134) or read
            as 0 over a declared value (`PLANAR_OVERRIDDEN_ATTR`, #1137), for the
            parent to log at INFO. `None` means the caller does not
            collect them.

    Raises:
        _PhotometricRefusal: if the *file* would carry more than one
            Photometric Interpretation -- judged on `ds` after the
            corrections, not on the declaration, so a
            multi-valued declaration the resolver has already answered
            (at one sample it answers MONOCHROME2) still exports.
    """
    # Every descriptor comes from one resolved geometry, so they agree
    # with the bytes by construction. They are Type 1 in the Image Pixel
    # Module and again in the Floating Point and Double Floating Point
    # Image Pixel Modules (PS3.3 C.7.6.24, C.7.6.25), so the float element
    # needs them too; and `_merge` has already written whatever
    # `attributes` declared, so a stale declaration would otherwise
    # describe a different image. Rows and Columns from the array's shape
    # beside SamplesPerPixel from `attributes` can disagree (Rows=3,
    # Columns=4, SamplesPerPixel=4), and pydicom refuses to decode that.
    #
    # `BitsAllocated` is deliberately not written here: the float arms set
    # 32 or 64 because those are the Enumerated Values the two float
    # modules require, and the integer arm derives `arr.itemsize * 8` from
    # the bytes it emits. They agree numerically; they are not the same
    # statement.
    #
    # `float_element` and `syntax_uid` have no defaults so a new call site
    # has to say which module's Photometric Interpretation rules apply and
    # what it is writing: inheriting the integer path's rules, or
    # "uncompressed", by omission would warn about every compressed export.
    #
    # A declaration this overrides is said (#736), as the integer arm says
    # a PixelRepresentation it overrides: INFO on `corrections`, no row,
    # because the file written agrees with its bytes. Only a write around
    # the entity reaches it -- `set_attr` refuses a geometry the resident
    # array cannot be read under, and a stored frame is re-read under the
    # edit or fails the export (#595) -- and it was the one rewrite here
    # that left no line at all. Here, not in the worker, so both pixel
    # arms say it.
    if corrections is not None:
        rewrite = _geometry_rewrite_note(geom, attributes)
        if rewrite is not None:
            corrections.append(rewrite)
    ds.Rows = geom.rows
    ds.Columns = geom.cols
    ds.SamplesPerPixel = geom.samples
    # The literal, not `pixel_geometry.TAG_NUMBER_OF_FRAMES`: this module
    # imports no tag constants and already spells every tag this way, and
    # a second spelling of a tag one file writes one way is how the two
    # answers start to disagree. Tags are lowercase-hex strings.
    if geom.frames > 1 or "0028,0008" in attributes:
        ds.NumberOfFrames = geom.frames

    # Photometric Interpretation is not derivable from an array --
    # three samples are equally RGB, YBR_FULL or YBR_RCT -- so only
    # an outright contradiction is corrected. None means the
    # declared value is coherent and `_merge` already put it on
    # `ds`; overwriting it is what relabelled every YBR instance.
    # This is *not* an `or`: the None arm is what lets YBR_FULL,
    # YBR_ICT and MONOCHROME1 survive a round trip.
    photometric = resolve_photometric_interpretation(attributes, geom.samples)

    # No float-only branch here, and that absence is load-bearing. A
    # `float_element` call arrives only from the worker arm that has just
    # refused `geom.samples > 1`, so on the float path the resolver runs
    # at `samples == 1` and can only answer None or MONOCHROME2 -- both
    # conformant under C.7.6.24/C.7.6.25. A new call site passing
    # `float_element=True` without that refusal upstream would write
    # `RGB` onto a float element.
    if photometric is None:
        photometric = attributes.get("0028,0004")
    # `YBR_FULL_422` names a layout -- two chroma samples per two
    # pixels, four bytes per pair -- that the array being written cannot
    # hold: it is `(rows, cols, 3)`, three full-resolution samples per
    # pixel, and `tobytes()` of that is a third longer than the label
    # promises. pydicom refuses the native file outright (`a third
    # larger than expected (192 vs 128 bytes)`) and decodes the JPEG 2000
    # one beneath a label the codestream contradicts. So the
    # sampling half of the label is corrected, to `YBR_FULL`, which
    # names exactly these bytes; the colour-space half, YBR, is the
    # declaration's and is kept, because three samples are equally RGB
    # or YBR and a relabel to RGB would be a label without its bytes.
    # Here and not in
    # `resolve_photometric_interpretation`, for the reason
    # `PlanarConfiguration` is written 0 here and not there: that
    # function answers what the graph should carry and is shared with
    # `set_pixel_data()`, which writes no file; this one describes the
    # element just written. Only ever reached at three or more samples:
    # at one the resolver has already answered MONOCHROME2, and two is a
    # shape no interpretation names, written as declared. The rule is
    # `_full_sample_label`'s, shared with an icon item's pixel door (#646).
    photometric = _full_sample_label(photometric, geom.samples)
    if photometric:
        # A label over pixels is Type 1, so one the file cannot encode
        # fails the file (#1063, #1078), in this library's words.
        # `_merge` wrote no element and no row for it (the label is in
        # `_ENCODED_ELSEWHERE`). Before X6 a `str` above U+00FF failed in
        # `dcmwrite` with `TypeError: function takes exactly 5 arguments
        # (1 given)`, and undecodable `bytes` failed at this assignment
        # with CPython's sentence, which quotes a byte and its offset.
        try:
            _refuse_text_the_file_cannot_encode(
                "CS", _export_value(photometric))
        except ValueError as exc:
            raise ValueError(
                f"the label for 0028,0004 cannot be written over pixels "
                f"({describe_exception(exc)}); the file is not "
                f"written") from None
        ds.PhotometricInterpretation = photometric

    # **The label is held against the syntax being written, and
    # this is the only place a label reaches a file *that has a pixel
    # element*** -- both pixel-writing worker arms, integer and float,
    # come through here, so neither can bypass a check placed here the
    # way a check inside the integer arm would be bypassed by the float
    # path.
    #
    # **The third arm does not come through here, and is judged
    # elsewhere.** An instance with no pixel element never calls this
    # function, and `_merge` has already put whatever `0028,0004` the
    # graph declared onto `ds`. The worker judges that arm itself, after
    # `_finalize_dataset`, with `_pixel_less_label_warning`: the same
    # table, a remedy true of a file with no pixels, and the syntax read
    # from `file_meta` because a pixel-less file stays native under
    # compression. Do not move that judgement in here: this function is
    # the pixel arms' contract, and its refusal of a multi-valued label
    # is true only of a file with pixels.
    #
    # It runs *after* the corrections above rather than on
    # `attributes`, so it judges what the file will carry: a declared
    # `YBR_FULL_422` has already become `YBR_FULL` and a `PALETTE
    # COLOR` at three samples has already become `RGB`, and warning
    # about either would name a label the file does not hold.
    #
    # One relabel is still ahead of this point and cannot be pulled
    # behind it: under JPEG 2000, `_compress_j2k` writes an `RGB` or
    # `YBR_ICT` source `YBR_RCT`, and it runs after the whole geometry
    # write. So the judgement below asks `_j2k_written_label`, the
    # encoder's own rule, for the label the file will carry (#1080):
    # `YBR_ICT` is off the J2K row, and judged as declared it would be
    # warned about under a label the file does not carry. The readback
    # remains the reader that sees a compressed file's final label.
    #
    # Two outcomes. A label the syntax does not admit is
    # **written as declared** and handed back on `warnings`: there are
    # formats this library can read and cannot write, and a
    # de-identified copy plus a row saying what could not be honoured
    # beats no copy at all. Relabelling is the thing that is not done
    # -- `RGB` over samples that were never inverse-transformed, or
    # `YBR_FULL` over samples PS3.3 C.7.6.3.1.2 gives a narrower range,
    # would be a new false claim rather than the source's own repeated.
    # A **multi-valued** label is refused, because no value can be
    # chosen without inventing one and the file could not be read back
    # (see `_PhotometricRefusal`).
    # Both halves read `ds`, never `attributes`, and for the refusal
    # that is not tidiness: at one sample the resolver has already
    # answered `MONOCHROME2`, so an instance whose *declaration* is
    # multi-valued still writes a single-valued, re-ingestible file.
    # Refusing it on the declaration would deny the caller an output
    # this library can read back, which is the one thing the refusal is
    # not for.
    # `(list, tuple, MultiValue)` is this file's spelling and all three
    # arrive: pydicom hands back a `MultiValue` for an element it holds,
    # the store hands back a `list`, and `MultiValue` is a
    # `MutableSequence` and *not* a `list`, so the two-name form silently
    # never fires. See `_fallback_multivalue`.
    written = ds.get("PhotometricInterpretation")
    if isinstance(written, (list, tuple, MultiValue)) and len(written) > 1:
        raise _multi_valued_refusal(written)
    if warnings is not None:
        # Judged as the file will carry it: under JPEG 2000 the encoder
        # writes every transformed source `YBR_RCT` (`_j2k_written_label`,
        # #1080), after this runs. Under any other syntax the label is
        # written as it stands.
        judged = _written_photometric(ds.get("PhotometricInterpretation"))
        if str(syntax_uid) == str(JPEG2000Lossless):
            judged = _j2k_written_label(judged, geom.samples)
        warning = _photometric_warning(judged, syntax_uid, has_pixels=True,
                                       remedy=remedy)
        if warning is not None:
            warnings.append(warning)

    # Planar Configuration describes the pixel element *just written*,
    # and that element is interleaved -- isocenter holds and stores
    # pixels interleaved, always (see `SidecarPixelLoader.__call__`).
    # So this is not "write a default when none was declared": a
    # declared 1 is a claim about the source file, `_merge` has already
    # stamped it onto `ds` by the time this runs, and leaving it there
    # labels interleaved bytes as planar -- a corrupt exported file with
    # no error, no warning and no DATA_LOSS row. `_READBACK_DESCRIPTORS`
    # does not include this element; only `verify_readback=True`'s pixel
    # decode would see it (a PC 1 label over interleaved bytes decodes to
    # different samples).
    #
    # The `samples < 3` half of `planar_configuration_default` is kept
    # deliberately, spelled out here: an unconditional write would add
    # (0028,0006) to every monochrome export, an element those files
    # must not carry. `planar_configuration_default` itself has its other
    # caller, `set_pixel_data()`, where a declared value is not
    # overwritten, because that path writes no file.
    if geom.samples >= 3:
        ds.PlanarConfiguration = 0
        # The 0 was inferred at ingest when the source stated none
        # (#1134): said at INFO, as the #736 notes are, with no row and no
        # grade effect (owner ruling of 2026-10-16). Read from the key,
        # because the source may be gone and the store reopened.
        how = attributes.get(PLANAR_INFERRED_ATTR)
        if corrections is not None and how:
            corrections.append(_planar_configuration_note(how))
        # Or a declared value read as 0 under a syntax whose stream fixes
        # the layout (#1137), said the same way, from its own key.
        if corrections is not None and attributes.get(PLANAR_OVERRIDDEN_ATTR):
            corrections.append(_planar_configuration_override_note())


def _stored_width(arr: np.ndarray, attributes) -> Tuple[int, Optional[str]]:
    """BitsStored for the integer pixel element written from `arr`.

    A declared width is written when every sample fits it, and the
    array's own width (`BitsAllocated`, `itemsize * 8`) otherwise. A
    declaration that is absent, `''`, unparseable or non-scalar (a list
    such as `[12]` included) reads as "not declared", through
    `declared_int`, and gets the array's own width with nothing to
    report. The range is judged by the array's own signedness, not by
    declared PixelRepresentation; `bool` ranges as `uint8`.

    Args:
        arr (np.ndarray): The array the pixel element is written from.
        attributes (Mapping): The instance's attributes, read for
            BitsStored (0028,0101).

    Returns:
        Tuple[int, Optional[str]]: `(bits_stored, why)`. `why` is None
        when the declaration was kept or there was none, and otherwise
        says what about the declaration the bytes could not honour, for
        the worker to hand back on `ExportOutcome.corrections`. HighBit
        is not returned: the worker writes BitsStored - 1 beside it.
    """
    # BitsStored is a claim every conformant reader acts on: a native
    # sample is masked to BitsStored on read (-3024 under BitsStored 12
    # reads back as 1072), and a JPEG 2000 codestream carries the value
    # beneath a header that says it cannot. So the declaration is held
    # against the samples.
    #
    # The fallback is the container width, not the narrowest width that
    # holds the values: the narrowest is a property of one frame's content
    # and would put a different BitsStored on each slice of a series. A
    # declaration the values fit is kept for the same reason (12 on a CT
    # is the acquisition's claim). The cost: a series in which only some
    # slices overflow comes out with mixed BitsStored.
    #
    # `declared_int` is the one reading the geometry resolver and
    # `set_pixel_data()` use. Do not unwrap a one-element list here: a
    # second, more lenient reading of the same descriptor is how two
    # answers start to disagree.
    allocated = arr.itemsize * 8
    declared = declared_int(attributes, "0028,0101")
    if declared is None:
        return allocated, None
    # Checked before any range is built: pydicom refuses to decode
    # `BitsStored 17` over 16-bit bytes, and `1 << -1` raises.
    if not 1 <= declared <= allocated:
        return allocated, (
            f"BitsStored {declared} is not a width {arr.dtype} samples "
            f"can have (BitsAllocated {allocated})")
    # Nothing can overflow the container width, and skipping it skips the
    # min/max pass, the one cost here.
    if declared == allocated:
        return declared, None
    # The array's own signedness: the bytes are the array's, and a
    # declared PixelRepresentation that disagrees is a different defect.
    if arr.dtype.kind == "i":
        lo, hi = -(1 << (declared - 1)), (1 << (declared - 1)) - 1
        signed = "signed"
    else:
        lo, hi = 0, (1 << declared) - 1
        signed = "unsigned"
    seen_lo, seen_hi = int(arr.min()), int(arr.max())
    if lo <= seen_lo and seen_hi <= hi:
        return declared, None
    return allocated, (
        f"BitsStored {declared} cannot hold the pixel values: the array "
        f"holds {seen_lo}..{seen_hi} where {signed} {declared}-bit samples "
        f"span {lo}..{hi}")


def _width_notes(widened, declared_high_bit, bits_stored, high_bit) -> list:
    """The INFO notes for a BitsStored/HighBit written other than declared.

    One spelling for the top-level pixel element and an icon's, each of
    which writes `_stored_width`'s BitsStored and HighBit = BitsStored - 1
    and hands these back on `ExportOutcome.corrections`. A declared
    HighBit the file does not carry gets a note too, unless the width was
    widened, whose note already names the written HighBit.

    Args:
        widened (Optional[str]): `_stored_width`'s reason, or None.
        declared_high_bit (Optional[int]): The declared HighBit, read
            with `declared_int`, or None.
        bits_stored (int): The BitsStored written.
        high_bit (int): The HighBit written.

    Returns:
        list: Zero or one note strings.
    """
    # INFO, not WARNING: the written file is conformant, the samples are
    # unchanged, and an ingested file's declaration already has ingest's
    # own row. Nothing in the graph marks which instances those are, so a
    # WARNING here would write a second row per instance of every such
    # cohort re-exported. "Written with", because the BitsStored named may
    # be one nobody declared.
    if widened is not None:
        return [f"{widened}; written with BitsStored {bits_stored} "
                f"and HighBit {high_bit}, the array's own width"]
    if declared_high_bit is not None and declared_high_bit != high_bit:
        return [f"HighBit {declared_high_bit} was declared; written "
                f"with BitsStored {bits_stored} and HighBit "
                f"{high_bit}, because the samples are right-aligned "
                f"and PS3.5 8.1.1 puts their most significant bit at "
                f"BitsStored - 1. The samples are unchanged."]
    return []


#: The descriptors the readback compares first, by pydicom keyword. The
#: four geometry descriptors can describe a different image than the
#: pixels beside them, and BitsAllocated can be rewritten from the tag
#: side. This is the descriptor half; the pixels are decoded and compared
#: after it, so a descriptor failure keeps its own message.
#:
#: `PhotometricInterpretation` **is deliberately not a sixth row.** Every
#: keyword here is compared against the dataset the *worker serialized*,
#: and the worker writes that label onto that dataset itself -- so both
#: sides would come from the same assignment and agree by construction,
#: whatever the writer got wrong: a check that cannot fail. The label is
#: judged instead against the transfer syntax the file carries, which is
#: not on `ds` at all: see `_readback_label_mismatch`.
_READBACK_DESCRIPTORS = ("Rows", "Columns", "SamplesPerPixel",
                         "NumberOfFrames", "BitsAllocated")


def _bit_patterns(arr: np.ndarray) -> np.ndarray:
    """`arr` flattened and viewed as unsigned integers of its own width.

    `bool` is viewed as the `uint8` it is written as. No copy is made
    unless `arr` is not contiguous.

    Args:
        arr (np.ndarray): The array to view.

    Returns:
        np.ndarray: A 1-D unsigned view of the same bits.
    """
    # The readback compares bit patterns rather than values, for floats
    # above all: NaN is not equal to itself and -0.0 equals 0.0, so a value
    # compare fails a correct file holding a NaN and passes one whose sign
    # bit was lost. A view, not `tobytes()`: that would add two transient
    # full copies of a large multi-frame.
    flat = arr.reshape(-1)
    if flat.dtype == np.bool_:
        flat = flat.view(np.uint8)
    return flat.view(np.dtype(f"u{flat.itemsize}"))


def _readback_pixel_mismatch(decoded: np.ndarray, written: np.ndarray,
                             pixel_representation=None) -> Optional[str]:
    """Why `decoded` is not bit for bit `written`, or None if it is.

    Args:
        decoded (np.ndarray): The array read back from the file.
        written (np.ndarray): The array the pixel element was written
            from.
        pixel_representation (Optional[int]): The file's own
            PixelRepresentation, named in the reason when the two arrays
            disagree about signedness.

    Returns:
        Optional[str]: The reason, or None when every sample matches.
    """
    if written.dtype == np.bool_:
        written = written.view(np.uint8)
    # Size, not shape: the descriptors are already compared, and pydicom
    # squeezes a single frame and a single sample out of the shape.
    #
    # **The dtype comparison is not redundant with the bitwise compare
    # below.** int16 [-1, -2, -3] declared PixelRepresentation 0 reaches
    # the file with every bit intact, so the bit patterns agree -- and a
    # reader gets uint16 [65535, 65534, 65533]. Only the dtype says so.
    if decoded.dtype != written.dtype or decoded.size != written.size:
        reason = (f"the written pixel data decodes as {decoded.dtype} x "
                  f"{decoded.size} where {written.dtype} x {written.size} "
                  f"was written")
        kinds = {decoded.dtype.kind, written.dtype.kind}
        if kinds == {"i", "u"}:
            # Signed against unsigned: the element that decides it is
            # PixelRepresentation, so the reason points the reader there.
            reason += (
                f"; the file declares PixelRepresentation "
                f"{pixel_representation} "
                f"({'unsigned' if decoded.dtype.kind == 'u' else 'signed'}) "
                f"where "
                f"{'signed' if written.dtype.kind == 'i' else 'unsigned'} "
                f"samples were written")
        return reason
    differ = _bit_patterns(decoded) != _bit_patterns(written)
    count = int(np.count_nonzero(differ))
    if count == 0:
        return None
    first = int(np.argmax(differ))
    got = decoded.reshape(-1)[first].item()
    want = written.reshape(-1)[first].item()
    return (f"the written pixel data decodes to different samples: "
            f"{count} of {written.size} differ, first at flat index "
            f"{first} ({got!r} read back where {want!r} was written)")


def _a_frame_compression_cannot_carry(readback, label) -> bool:
    """Whether a delivered transform label sits on a frame #771 writes raw.

    True for `YBR_ICT`/`YBR_RCT` on an integer `PixelData` whose
    BitsAllocated and SamplesPerPixel `_j2k_encodable` refuses: compressing
    would not apply the transform the label names, so the table's remedy
    to compress is false for it.
    """
    if label not in ("YBR_ICT", "YBR_RCT") or "PixelData" not in readback:
        return False
    try:
        bits = int(readback.BitsAllocated)
        samples = int(readback.get("SamplesPerPixel", 1) or 1)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False
    if bits <= 0 or bits % 8:
        return False
    return not _j2k_encodable(bits // 8, samples > 1)


def _readback_label_mismatch(readback) -> Optional[str]:
    """Why the delivered label is not one its syntax admits, or None.

    Structural, not a colour-space check: it asks whether a conformant
    reader could take this label under this syntax at all, so `RGB` over
    YBR samples passes. A label with more than one value fails on the
    arity. None, too, when the file carries no
    `PhotometricInterpretation`, when its syntax has no row in
    `_ADMISSIBLE_PHOTOMETRICS`, or when the label (normalized by
    `_written_photometric`) is admitted. Reads every file, whichever
    write arm produced it, a hand-built one included.

    Args:
        readback (pydicom.Dataset): The file as read back, with its
            `file_meta`.

    Returns:
        Optional[str]: The reason, or None.
    """
    # Read entirely off `readback`, never `ds` or `ctx`: the syntax is not
    # on `ds` at all, and under JPEG 2000 the label on `ds` is not the
    # label in the file, since `_compress_j2k` relabels an `RGB` source
    # `YBR_RCT` after the geometry was written. This is the only reader
    # that sees a compressed file's final label.
    #
    # A syntax with no row is not judged because the table holds measured
    # rows only (as `_FALLBACK_PHOTOMETRICS` does): "admit nothing" would
    # refuse hand-built files on a table nobody measured, and defaulting to
    # `_PHOTOMETRIC_ANY_SYNTAX` would assert that every unlisted syntax
    # carries the uncompressed set.
    #
    # No colour-space judgement: whether three samples are YBR or RGB has
    # no answer from the bytes, and this library makes no claim the bytes
    # cannot prove.
    if "PhotometricInterpretation" not in readback:
        return None
    label = readback.PhotometricInterpretation
    # Arity before normalization, because `_written_photometric` of a
    # `MultiValue` is the `str` of a list -- inadmissible under every
    # syntax, so the file would fail anyway, with a reason naming a
    # label no element carries.
    if isinstance(label, (list, tuple, MultiValue)) and len(label) > 1:
        # Not "this library cannot re-ingest it": that is true only of a
        # file with pixel data, where `ingest()` refuses the `MultiValue`
        # while decompressing. A *pixel-less* file with two labels
        # re-ingests cleanly and the graph comes back carrying both -- so
        # the fault named here is the arity itself, which is true of either.
        return (f"PhotometricInterpretation (0028,0004) is VM 1; the "
                f"written file reads back as {len(label)} values "
                f"({', '.join(_cs_quoted(str(v)) for v in label)})")
    syntax = str(getattr(readback.file_meta, "TransferSyntaxUID", "") or "")
    normalized = _written_photometric(label)
    found = _label_inadmissibility(normalized, syntax)
    if found is None:
        return None
    clause, remedy = found
    # The write arms both write an inadmissible label as declared with a
    # warning, the pixel-less one included, so a remedy about the pixels
    # is offered only where the file has a pixel element.
    if not any(kw in readback for kw in _PIXEL_ELEMENTS):
        remedy = _PHOTOMETRIC_NO_PIXELS
    elif _a_frame_compression_cannot_carry(readback, normalized):
        # The table's ICT/RCT remedy says to compress, which is false for
        # a frame the #771 fallback writes uncompressed under compression
        # too; the warning's door passes the same remedy (review of #900,
        # F4). Read off the file alone, as everything here is.
        remedy = _PHOTOMETRIC_J2K_FALLBACK
    # Quoted as the write-side WARNING quotes it, in ASCII. Raw, a label
    # ending in a no-break space reached the row as `'RGB '`: the report
    # flattens whitespace, and the row named a conformant spelling.
    return (f"PhotometricInterpretation reads back as "
            f"{_cs_quoted(normalized)}, "
            f"which the transfer syntax the file was written under does "
            f"not admit ({syntax}): {clause} {remedy}")


def _readback_waveform_mismatch(readback, written: bytes) -> Optional[str]:
    """Why the file's `WaveformData` is not `written`, or None if it is.

    One trailing ``\\x00`` on an odd-length value is not a difference, and
    only on an odd-length value: an even-length value is written as it
    is, so any tail there is a difference.

    Args:
        readback (pydicom.Dataset): The file as read back.
        written (bytes): The waveform bytes that were written.

    Returns:
        Optional[str]: The reason, or None when the bytes match.
    """
    # `save_as` pads an odd-length OB/OW value to even length with one zero
    # byte (6401 bytes written, 6402 read back), so a plain byte compare
    # fails every correct odd-length waveform, an 8-bit one say.
    try:
        read = bytes(readback.WaveformSequence[0].WaveformData)
    except (AttributeError, IndexError):
        read = b""
    if read == written or (len(written) % 2 == 1
                           and read == written + b"\x00"):
        return None
    common = min(len(read), len(written))
    count = int(np.count_nonzero(
        np.frombuffer(read, np.uint8, common)
        != np.frombuffer(written, np.uint8, common)))
    count += abs(len(read) - len(written))
    return (f"the written WaveformData reads back as different bytes "
            f"({count} of {len(written)} differ)")


def _verify_readback(path: str, ds, written_pixels=None,
                     written_waveform=None) -> None:
    """Re-read a just-written file and hold it against what was meant.

    The opt-in check behind `export(verify_readback=True)`: it asserts
    that a file exists that decodes to what the export meant, not only
    that the write did not raise. One `dcmread`, then four comparisons,
    in this order:

    1. **Descriptors** (`_READBACK_DESCRIPTORS`), against the dataset the
       worker serialized, not against `inst.attributes`.
    2. **The Photometric Interpretation the file carries**, against the
       transfer syntax it was written under (`_readback_label_mismatch`).
       This is structural: `RGB` over YBR samples passes, and so does a
       file under a syntax with no row in `_ADMISSIBLE_PHOTOMETRICS`.
       The default export writes an inadmissible label as declared with
       a `WARNING` row; under `verify_readback=True` that file fails
       here.
    3. **Pixels**, when `written_pixels` is given: the file is decoded
       the way `ingest()` reads it (`_decode_pixels`, stored samples,
       `as_rgb=False`) and compared bit for bit, so a native sample
       outside the declared BitsStored fails. A file labelled with a
       colour space pydicom converts (`_PYDICOM_CONVERTS`), over samples
       that are not unsigned 8-bit, is decoded a second time with the
       conversion, so a file this library cannot ingest fails too.
    4. **Waveform bytes**, when `written_waveform` is given, allowing
       the one pad byte `save_as` adds to an odd-length value
       (`_readback_waveform_mismatch`).

    `None` for either means no such element was written, and that
    comparison is skipped. Nested pixel payloads such as icons are not
    compared.

    It compares values, not value representations: an element is not
    checked for the VR it was written under (#694). A long value that the
    export writes as `UN` or `UC` (#692, #901) passes, and so does a
    relabel by pydicom's writer; none was found over 71 of pydicom's
    bundled test files that export.

    Called against the temporary file, before the rename that publishes
    it, so a raise here means the file is never delivered: the caller
    records `ExportOutcome(ok=False)`, an `ERROR` audit row, and the run
    grades `REVIEW_REQUIRED`.

    Args:
        path (str): The written (temporary) file.
        ds (pydicom.Dataset): The dataset the worker serialized.
        written_pixels (Optional[np.ndarray]): The array the pixel
            element was written from, after redaction and geometry, or
            None when no pixel element was written.
        written_waveform (Optional[bytes]): The waveform bytes written,
            or None when none were.

    Raises:
        RuntimeError: The file cannot be read back or decoded, or any
            comparison fails. The message starts "Readback verification
            failed:". When it wraps a read or decode failure, it names that
            exception's type as well as its text; a comparison failure
            names only what differed.
    """
    # Two contracts: best effort by default (a de-identified copy the
    # caller can fix beats no copy), conformance on request. Step 2 is the
    # one check that refuses something the worker writes on purpose.
    #
    # Reasons are spelled by `describe_exception`, which names the type
    # too: a message-less `StopIteration()` would otherwise read "could not
    # be decoded ()".
    try:
        readback = pydicom.dcmread(path)
    except Exception as exc:
        # Without paths: `path` is `<output path>.<pid>.<thread id>.tmp`, under
        # `Subject_<Patient ID>/`, and this message becomes the export's
        # `ERROR` row, where the outer spelling cannot strip it.
        raise RuntimeError(
            f"Readback verification failed: the written file could not be "
            f"read back ({describe_exception_without_paths(exc)})") from exc

    # Against the serialized `ds`, never `inst.attributes`: the worker
    # corrects stale declared descriptors on the way out (resolved
    # geometry; `BitsAllocated` from `itemsize`), so the raw attributes
    # are the one baseline guaranteed to disagree with a correct file.
    mismatches = [
        f"{kw} reads back as {getattr(readback, kw, None)!r} where "
        f"{getattr(ds, kw, None)!r} was written"
        for kw in _READBACK_DESCRIPTORS
        if getattr(readback, kw, None) != getattr(ds, kw, None)]
    if mismatches:
        raise RuntimeError(
            "Readback verification failed: " + "; ".join(mismatches))

    # Before the decode, not after: a label the syntax does not admit
    # has to be named as such. An **undefined** label is what makes the
    # order observable -- pydicom raises `Unknown (0028,0004)
    # 'Photometric Interpretation' value 'NONSENSE'` from the decoder,
    # which sends the reader of a compliance report to the pixels for a
    # fault that is in one element of the header. The same is true of
    # any label pydicom does not recognise, a non-upper-case spelling
    # included. Do not "simplify" the order on the evidence of the
    # inadmissible labels: `YBR_ICT`, `YBR_RCT` and both `YBR_PARTIAL_*`
    # decode cleanly at (rows, cols, 3), since pydicom special-cases the
    # byte count only for `YBR_FULL_422`, so for them the order changes
    # nothing; the undefined label is the whole of the reason.
    reason = _readback_label_mismatch(readback)
    if reason is not None:
        raise RuntimeError(f"Readback verification failed: {reason}")

    # Skipped on None rather than attempted and caught: both decoders raise
    # `AttributeError` on a file with no pixel element, and catching that
    # would also pass a file whose pixel element vanished.
    if written_pixels is not None:
        # Through `_decode_pixels`, the door `ingest()` reads through, so
        # this reads what a re-ingest would. `pixel_array` alone fails every
        # healthy 16-bit colour JPEG 2000 export (pydicom with only Pillow
        # cannot decode it), and `imagecodecs` alone would verify a reading
        # nobody makes. Stored samples, because those are what was written.
        try:
            decoded, _ = _decode_pixels(readback, as_rgb=False)
        except Exception as exc:
            raise RuntimeError(
                f"Readback verification failed: the written pixel data "
                f"could not be decoded ({describe_exception(exc)})"
            ) from exc
        reason = _readback_pixel_mismatch(
            decoded, written_pixels,
            getattr(readback, "PixelRepresentation", None))
        if reason is not None:
            raise RuntimeError(f"Readback verification failed: {reason}")

        # **And the decode `ingest()` makes, where it differs.** The
        # decode above asks for the stored samples, because those are
        # what was written; `ingest()` asks pydicom's default, which
        # converts a YBR_FULL family to RGB and refuses anything but
        # unsigned 8-bit samples doing it. Without this, a native 16-bit
        # `YBR_FULL` file would pass here while `ingest()` and
        # `pixel_array` both refuse it -- the contract is "this library can
        # read it back". After the exact compare, so a sample mismatch
        # keeps its more specific reason.
        #
        # Gated on the label **and** the decoded dtype. Unsigned 8-bit is
        # exactly what the conversion accepts, so the second decode cannot
        # change that verdict, and it costs a large multi-frame JPEG 2000
        # file a second full decode and a float32 copy of the array. **Not**
        # on BitsAllocated: int8 is BitsAllocated 8 and the conversion
        # refuses it.
        if _written_photometric(getattr(
                readback, "PhotometricInterpretation", None)) \
                in _PYDICOM_CONVERTS \
                and not _pydicom_converts_samples_of(decoded.dtype):
            try:
                _decode_pixels(readback)
            except Exception as exc:
                raise RuntimeError(
                    f"Readback verification failed: the written file "
                    f"cannot be ingested by this library "
                    f"({describe_exception_without_paths(exc)})") from exc

    if written_waveform is not None:
        reason = _readback_waveform_mismatch(readback, written_waveform)
        if reason is not None:
            raise RuntimeError(f"Readback verification failed: {reason}")


#: The attestation `RedactionService` writes on every path that actually
#: modified pixels. Named here because the export gate reads it and
#: `services.py` writes it, and a string spelled twice is a string that can
#: be spelled differently once.
REDACTION_HASH_ATTR = "_ISOCENTER_REDACTION_HASH"

#: The mark `redact()` leaves on an instance it skipped (#668): its
#: redaction ended the worker it ran on, or did not finish within the time
#: bound, twice, the second time alone; or no worker could start. Here, beside
#: the hash, because the export gate (`Session._build_export_plan`) reads it
#: and `session` writes it. Its value is one of `REDACTION_NOT_DONE_WHY`'s,
#: which the withhold row quotes; never text from the image, never a path.
#: An `_`-prefixed key: `_merge` never writes it, and `attributes_json`
#: keeps it as it keeps the hash. Written directly, never through
#: `set_attr`, which lower-cases its key.
REDACTION_NOT_DONE_ATTR = "_ISOCENTER_REDACTION_NOT_DONE"

#: `REDACTION_NOT_DONE_ATTR`'s value for each kind of report the pool makes.
REDACTION_NOT_DONE_WHY = {
    _TaskEndedItsWorker: "ended its worker",
    _TaskDidNotFinish: "did not finish",
    _TaskNotRun: "not run",
}


#: Icon Image Sequence, in the lowercase-hex spelling item paths use.
_ICON_IMAGE_SEQUENCE_TAG = "0088,0200"


def _is_own_icon_path(path) -> bool:
    """Is this nested payload the carrier's own icon?

    True exactly for a depth-1 Icon Image Sequence item: a path of one step
    whose sequence is (0088,0200). Everything else -- an icon under
    Referenced Image Sequence, an icon inside an icon, pixel data under any
    other sequence -- is *foreign* and keeps the store-wide gate.

    Args:
        path (tuple): The payload's `iter_item_tree` path.

    Returns:
        bool: True for the carrier's own icon.
    """
    # A depth-1 icon thumbnails its carrier (PS3.3 C.7.6.1.1.6), so it can
    # only show what *this* instance's redaction removed, and gating it per
    # instance cannot fail open. Any other payload may thumbnail a different
    # instance. Decided from the path alone, never by following a
    # reference: redaction's `regenerate_uid()` breaks the reference for
    # exactly the instances that were redacted.
    return len(path) == 1 and path[0][0] == _ICON_IMAGE_SEQUENCE_TAG


def redaction_in_effect(instances: Iterable["Instance"]) -> bool:
    """Does any instance this export can see carry a redaction attestation?

    The store-wide half of the nested-icon gate: when True, every nested
    icon that is **not** its carrier's own depth-1 Icon Image Sequence
    item (`_is_own_icon_path`) is dropped from the export, whichever
    instance carries it. The carrier's own icon is gated per instance by
    the worker instead. The session adds a configuration check of its own
    (a zones rule that matches a series in the store); `write_tree` uses
    this alone.

    Args:
        instances (Iterable[Instance]): Every instance this export can
            see. The session path passes the whole store; `write_tree`
            passes the tree it is about to write.

    Returns:
        bool: True when any instance carries the attestation.
    """
    # Store-wide on purpose; narrowing it for foreign icons is a
    # de-identification regression. Nothing in this pipeline scans or
    # redacts an icon: every pixel consumer (the burned-in scan, both
    # redaction paths, the export) reads `get_pixel_data()`, the top-level
    # frame only. So carrying icon bytes out of a session that redacted can
    # re-export a thumbnail of exactly what redaction zeroed.
    #
    # A per-instance gate is blind to an icon under Referenced Image
    # Sequence (0008,1140), a thumbnail of the *referenced* instance (PS3.3
    # C.7.6.16), and following the reference fails open: redaction calls
    # `regenerate_uid()`, so `ReferencedSOPInstanceUID` names a UID no
    # longer in the store for exactly the instances that were redacted.
    # Applying this store-wide answer to each carrier's own icon as well
    # would strip every unredacted instance's thumbnail once anything was
    # redacted.
    #
    # The attestation is the load-bearing half. `_redaction_zones_for`
    # looks zones up at export time from the current configuration, keyed
    # on the device serial number, while `RedactionService` redacts whatever
    # `rois` its caller passed, so the zones list is empty at export while
    # the pixels are redacted whenever the rule was edited, the serial
    # changed, the service was driven directly, or the series has no
    # equipment. Only the session can match rules to series, so it adds
    # the configuration check; a rule matching no series redacts nothing
    # and is no reason to drop an icon.
    return any(REDACTION_HASH_ATTR in inst.attributes for inst in instances)


def _redaction_icon_loss(path, terminal_tag, seq_tag, inst, ctx) -> Optional[str]:
    """Why the redaction gate drops this nested payload, or None.

    Two tiers. The carrier's own depth-1 icon (`_is_own_icon_path`) is
    dropped when this instance carries the redaction attestation or this
    export applies zones to it, whether or not that redaction then
    applies. Every other nested payload is dropped when the store-wide
    `ctx.drop_foreign_icons` is set.

    Args:
        path (tuple): The payload's `iter_item_tree` path.
        terminal_tag (str): The pixel element's tag, for the detail.
        seq_tag: The enclosing sequence's tag, for the detail.
        inst (Instance): The instance the worker holds.
        ctx (ExportContext): The export context.

    Returns:
        Optional[str]: The `DATA_LOSS` detail for a drop, one text per
        tier, or None when the gate keeps the payload.
    """
    # The attestation is still on `inst.attributes` because `_merge` never
    # mutates it. Zones count even when the redaction is declined: the icon
    # is still a thumbnail of pixels the caller asked to remove, and
    # failing closed is the answer.
    if _is_own_icon_path(path):
        if REDACTION_HASH_ATTR not in inst.attributes and not ctx.redaction_zones:
            return None
        return (f"Standard tag {terminal_tag} inside {seq_tag} was dropped "
                f"with its sequence item because this instance's pixel data "
                f"is redacted. An icon is a downsampled copy of a frame and "
                f"nothing scans or redacts one, so exporting it would ship a "
                f"thumbnail of what redaction removed.")
    if not ctx.drop_foreign_icons:
        return None
    return (f"Standard tag {terminal_tag} inside {seq_tag} was dropped with "
            f"its sequence item because this export redacts pixel data, and "
            f"an icon here may be a thumbnail of a redacted instance. Nothing "
            f"scans or redacts an icon, and a reference to a redacted "
            f"instance cannot be followed once redaction has regenerated its "
            f"UID.")


def _instances_in(patient, studies) -> Iterable["Instance"]:
    """Every instance under `studies`, for the store-wide redaction gate.

    Args:
        patient (Patient): The patient, whose studies are walked when
            `studies` is empty or None.
        studies (Optional[List[Study]]): The studies to walk.

    Yields:
        Instance: Each instance under them.
    """
    for study in studies or getattr(patient, "studies", ()):
        for series in study.series:
            yield from series.instances


def _resolve_ds_item(ds, path):
    """Follow an `iter_item_tree` path into a pydicom Dataset.

    The `ds`-side twin of `entities.resolve_item_path`, with its rule:
    None means "this item is gone", never "use the root instead".

    Args:
        ds (pydicom.Dataset): The dataset to walk.
        path (tuple): `(sequence_tag, index)` steps; an empty path
            resolves to None.

    Returns:
        Optional[tuple]: `(item, parent_ds, seq_tag)` -- the resolved item,
        the dataset holding the sequence it sits in, and that sequence's
        pydicom `Tag`. The last two are what lets the caller *remove* the
        item, which is the conformant outcome when its bytes cannot be
        written. None if any step does not resolve.
    """
    cur, parent, seq_tag = ds, None, None
    for tag_str, index in path:
        group, element = (int(x, 16) for x in tag_str.split(','))
        tag = Tag(group, element)
        if tag not in cur:
            return None
        sequence = cur[tag].value
        if index >= len(sequence):
            return None
        parent, seq_tag, cur = cur, tag, sequence[index]
    # Never fall back to the root: writing an icon's pixels onto the
    # instance would fabricate a top-level element that was never in the
    # file.
    if parent is None:
        return None
    return cur, parent, seq_tag


def _write_back_nested_pixels(ds, inst, ctx, losses, *, warnings,
                              corrections, withheld=None) -> None:
    """Put each carried nested payload back into its sequence item.

    A post-pass over the dataset `_merge_sequences` has already built.
    Wherever the bytes cannot be written -- the redaction gate, an item
    that is gone, a geometry that no longer fits, a failed restore -- the
    whole sequence item is removed and a `DATA_LOSS` row is appended to
    `losses`; descriptors are never left without data. A sequence left
    with no items is removed too.

    Each written icon gets BitsStored and HighBit by the top level's rule
    (`_stored_width`, HighBit = BitsStored - 1), with the `_width_notes`
    prefixed by the item's path on `corrections`. A declared `YBR_FULL_422`
    over three or more samples is written `YBR_FULL`, on the file's item
    only, by the top level's rule (`_full_sample_label`, #646). The
    Photometric Interpretation written is then judged against the
    uncompressed row
    (`_icon_label_warning`, `_icon_label_arity_warning`) and against the
    item's own sample count (`_icon_label_samples_warning`, #1081): an inadmissible,
    contradicted
    or multi-valued label is written as declared, with a WARNING on
    `warnings`. A removed item is not judged; it carries its own loss
    row. The icon is always written raw, whatever `ctx.compression` is.

    Args:
        ds (pydicom.Dataset): The dataset being written; edited in place.
        inst (Instance): The instance, for its `_nested_pixel_refs` and
            the graph items' descriptors.
        ctx (ExportContext): The export context, for the redaction gate.
        losses (list): Appended to with `(scope, detail)` per payload not
            written.
        warnings (list): Appended to with label warnings. Keyword-only,
            no default.
        corrections (list): Appended to with width notes, and with
            the #1134 note for an icon whose Planar Configuration was inferred
            at ingest. Keyword-only, no default.
        withheld (dict, optional): `{id(item): reason}` from
            `_merge_sequences` for icon items whose label could not be
            written: each is removed under one row, its pixels not
            restored (owner ruling Q6).
    """
    # A post-pass rather than a change to `_merge_sequences`: the merge
    # walks `{tag: DicomSequence}` with no notion of a path, and this
    # worker serves both export paths (`write_tree` and `session.export()`
    # dispatch the same worker), so the post-pass cannot land on one path
    # only.
    #
    # Never descriptors without data: leaving them would violate the Type
    # 1 requirements of the Icon Image Macro (PS3.3 C.7.6.1.1.6), so the
    # conformant output is no item at all, as for discarded multiplex
    # groups.
    #
    # Every path is resolved and every outcome decided *before* anything is
    # removed. Two icons under one parent: remove item 0 first and item 1
    # slides into index 0, so its path resolves to a live item that is not
    # its own, and an interleaved loop would file a "gone" row while leaving
    # it in the file. Removal is then by object identity, not by recorded
    # index, because two identical icon `Dataset`s compare equal.
    refs = getattr(inst, "_nested_pixel_refs", None) or {}

    removals, writes = [], []
    for (path, terminal_tag), ref in refs.items():
        resolved = _resolve_ds_item(ds, path)
        # The graph item, for its descriptors. `ds`'s sequences were built
        # from `inst.sequences` by `_merge_sequences` a few lines above, so
        # the two cannot disagree about what sits at this path -- and
        # reading the geometry from the graph is what lets ONE function
        # assemble it, here and at the ingest that recorded the provenance.
        graph_item = resolve_item_path(inst, path)
        if resolved is None or graph_item is None:
            # The item was removed between ingest and export. Nothing to
            # take out of the file and nothing to write; just say so.
            losses.append((LOSS_SCOPE_STANDARD, (
                f"Standard tag {terminal_tag} was carried in the store but "
                f"the sequence item it belongs to is no longer in the "
                f"object graph, so it is not in the exported file.")))
            continue

        item, parent, seq_tag = resolved

        # SIGNAL: acquired content that was in the source and is not in
        # the export, which grades; under STANDARD a redaction that
        # stripped every thumbnail would grade PASS. The three other icon
        # losses in this loop stay STANDARD: an item gone or reordered, or
        # a failed restore, are not losses redaction caused.
        redacted = _redaction_icon_loss(path, terminal_tag, seq_tag, inst, ctx)
        if redacted is not None:
            removals.append((parent, seq_tag, item))
            losses.append((LOSS_SCOPE_SIGNAL, redacted))
            continue

        # An icon whose label could not be written (Q6): withheld, its
        # pixels not restored, under its one row. After the redaction
        # gate, whose SIGNAL row grades.
        if withheld and id(item) in withheld:
            removals.append((parent, seq_tag, item))
            losses.append(_withheld_icon_row(path, withheld[id(item)]))
            continue

        # The shifted-index guard. Position is the only identity a sequence
        # item has, and the path was recorded at ingest: remove an earlier
        # sibling in between and this path still resolves, to a *neighbour*.
        # Comparing the descriptors the bytes were taken from against the
        # ones the destination declares is what tells the two apart.
        #
        # It has to be here, explicitly, because the loader does not raise:
        # its padding fallback truncates a too-long frame into the target
        # shape and returns a 1-D array for a too-short one. See
        # `NestedPixelRef`. Descriptors rather than byte counts because
        # `BitsAllocated // 8` is 0 for a 1-bit icon.
        #
        # Not a proof of identity -- two icons of equal geometry are
        # indistinguishable by it -- but it converts the detectable half of
        # the failure from silent wrong bytes into a reported loss.
        geometry = nested_item_geometry(graph_item.attributes)
        if ref.geometry is not None and geometry != ref.geometry:
            removals.append((parent, seq_tag, item))
            losses.append((LOSS_SCOPE_STANDARD, (
                f"Standard tag {terminal_tag} inside {seq_tag} was not "
                f"restored: the sequence item at its recorded position now "
                f"declares {geometry} where the stored bytes were taken "
                f"from {ref.geometry}, so an item was removed or reordered "
                f"after ingest. Its item was dropped rather than filled "
                f"with another item's pixels.")))
            continue

        try:
            decoded = SidecarPixelLoader(
                ref.sidecar_path, ref.offset, ref.length, ref.alg,
                metadata=_nested_loader_metadata(geometry, ref, inst))()
        except Exception as exc:  # pylint: disable=broad-except
            removals.append((parent, seq_tag, item))
            losses.append((LOSS_SCOPE_STANDARD, (
                f"Standard tag {terminal_tag} inside {seq_tag} could not be "
                f"restored from the sidecar ({describe_exception(exc)}); "
                f"its sequence item was "
                f"dropped rather than exported with descriptors and no "
                f"pixel data.")))
            continue

        writes.append((path, graph_item, item, terminal_tag, decoded,
                       geometry[4], geometry[2]))

    for path, graph_item, item, terminal_tag, decoded, bits, samples in writes:
        group, element = (int(x, 16) for x in terminal_tag.split(','))
        # PS3.5: `OW` above 8 bits allocated, `OB` at or below. Derived from
        # the item's own BitsAllocated rather than carried on the blob:
        # this VR reaches the file, since every file the export writes
        # states each VR (Explicit VR Little Endian or JPEG 2000, #1107),
        # and one rule beats a stored value that can disagree with the
        # descriptor beside it.
        vr = 'OW' if bits > 8 else 'OB'
        # Unconditionally raw, and it does not consult `ctx.compression`.
        # `use_compression=True` J2K-compresses the top-level frame only,
        # deliberately: an icon is a thumbnail, the saving is nil, and a
        # second encoder call per instance is not.
        item.add_new(Tag(group, element), vr, decoded.tobytes())
        # A 1-bit icon is written as the top level writes a 1-bit image:
        # BitsAllocated from the array, which the loader returns one byte
        # per sample, so BitsAllocated 8 with BitsStored 1 below. Left at
        # the declared 1, the file would hold unpacked bytes where a reader
        # unpacks bits, and pydicom's `pixel_array` raises `TypeError`.
        # PS3.3 C.7.6.1.1.6 permits 1 or 8. Re-packing to keep the declared
        # 1 would be a second rule at a second depth. The graph keeps the
        # declared value; only the file changes.
        if bits == 1:
            item.BitsAllocated = decoded.itemsize * 8
        # BitsStored and HighBit, by the top level's rule, so an icon's
        # HighBit is BitsStored - 1 as ingest's HighBit row says, and a
        # JPEG-LS icon whose samples overflow its declared BitsStored is
        # not masked by conformant readers. Only where the item declares a
        # BitsStored: a hand-built item with none is not given one.
        # PixelRepresentation, and BitsAllocated other than 1, are left as
        # declared -- the loader's dtype was built from them
        # (`_nested_loader_metadata`), so the array already agrees.
        if declared_int(graph_item.attributes, "0028,0101") is not None:
            item.BitsStored, widened = _stored_width(
                decoded, graph_item.attributes)
            item.HighBit = item.BitsStored - 1
            corrections.extend(
                f"At {_item_path_words(path)}: {note}"
                for note in _width_notes(
                    widened, declared_int(graph_item.attributes, "0028,0102"),
                    item.BitsStored, item.HighBit))
        # The top level's Planar Configuration note, at this depth
        # (#1134): the item holds the 0 ingest inferred, which `_merge`
        # has written, and the key says it was inferred. Only for an item
        # written here; a removed one carries its own loss row.
        how = graph_item.attributes.get(PLANAR_INFERRED_ATTR)
        if how:
            corrections.append(
                f"At {_item_path_words(path)}: "
                f"{_planar_configuration_note(how)}")
        # And the override's note, at this depth (#1137).
        if graph_item.attributes.get(PLANAR_OVERRIDDEN_ATTR):
            corrections.append(
                f"At {_item_path_words(path)}: "
                f"{_planar_configuration_override_note()}")
        # The label, judged where the pixel element is written: this is the
        # icon's pixel door, as `_write_pixel_geometry` is the top level's.
        # The pydicom item carries `_merge_sequences`' respelling.
        #
        # First the top level's fold (#646): the bytes just written are
        # full samples, interleaved, whatever the item declares, so a
        # declared `YBR_FULL_422` over three of them is written
        # `YBR_FULL`, as `_write_pixel_geometry` writes it. On the
        # pydicom item only -- the graph keeps its declaration -- and
        # before the judgement, which must read the label the file
        # holds. The sample count is the item's own, the one the loader
        # shaped `decoded` by. No note, because the top level writes
        # none. Until #646 the label reached the file as declared, and
        # this library's own re-ingest dropped that icon's pixels.
        #
        # Not for a label the graph holds as `bytes`, alone or in a list:
        # that is written as held (#612, owner ruling of 2026-10-11), and
        # pydicom hands the item's value back as text, a list of one as
        # that one value, so the helper cannot tell.
        label = item.get("PhotometricInterpretation")
        folded = label if _holds_bytes(
            graph_item.attributes.get("0028,0004")) \
            else _full_sample_label(label, samples)
        if folded is not label:
            item.PhotometricInterpretation = label = folded
        at = _item_path_words(path)
        if isinstance(label, (list, tuple, MultiValue)) and len(label) > 1:
            warnings.append(_icon_label_arity_warning(label, at))
        else:
            judged = _icon_label_warning(_written_photometric(label), at)
            if judged is None:
                judged = _icon_label_samples_warning(label, samples, at)
            if judged is not None:
                warnings.append(judged)

    # Every icon item left holding no Pixel Data (#1082): its pixels were
    # not ingested, so `_merge_sequences` wrote its descriptors alone.
    # After the writes above, and before any removal, so the paths are
    # the file's as built; an item already decided is not reported twice.
    _drop_icons_without_pixels(
        ds, removals, losses,
        decided={id(item) for _parent, _tag, item in removals},
        withheld=withheld)

    for parent, seq_tag, item in removals:
        sequence = parent[seq_tag].value
        for index in range(len(sequence) - 1, -1, -1):
            if sequence[index] is item:
                del sequence[index]
                break
        if not len(sequence):
            # An empty sequence is not the same thing as an absent one, and
            # Icon Image Sequence is Type 3 wherever the macro is included
            # -- so absent is conformant and a zero-item sequence is just an
            # assertion about nothing.
            del parent[seq_tag]


#: Icon Image Sequence, as a path step spells it.
ICON_IMAGE_SEQUENCE = "0088,0200"


def _label_not_written(attributes, ds_item, rows) -> Optional[str]:
    """Why an item's declared (0028,0004) is not on `ds_item`, or None.

    None when the item declares no label (absent, `None` or empty), or
    the merge wrote it. Otherwise the reason its loss row carries, and
    that row is taken out of `rows` (edited in place).

    Args:
        attributes (Mapping): What the item's merge read.
        ds_item (pydicom.Dataset): The item the merge built.
        rows (list): That merge's `(scope, detail)` rows.
    """
    # The discriminator is the declaration, never the dataset alone: an
    # icon that never declared a label is written as it always was.
    declared = attributes.get("0028,0004")
    if declared is None or _is_zero_length(declared) \
            or "PhotometricInterpretation" in ds_item:
        return None
    reason = "it could not be written"
    for entry in list(rows):
        detail = entry[1]
        if detail.startswith("Tag ") and \
                "0028,0004 not exported (data loss): " in detail:
            reason = detail.split("(data loss): ", 1)[1]
            rows.remove(entry)
    return reason


def _withheld_icon_row(path, reason) -> Tuple[str, str]:
    """The one row for an icon item withheld because its label could not
    be written (owner ruling Q6 of 2026-11-25)."""
    return (LOSS_SCOPE_STANDARD, (
        f"Icon Image Sequence item at {_item_path_words(path)} was not "
        f"exported: its Photometric Interpretation (0028,0004) could not "
        f"be written ({reason}), and an icon item's pixels without their "
        f"label describe no image (PS3.3 C.7.6.1.1.6)."))


def _drop_icons_without_pixels(ds, removals, losses, *, decided,
                               withheld=None) -> None:
    """Mark for removal every icon item holding no Pixel Data, with its row (#1082).

    Walks `ds` at every depth. An Icon Image Sequence item with no
    `(7FE0,0010)` is one whose pixels were not ingested (the decode
    failed, or its syntax is not carried), and its descriptors without
    pixels describe no image (PS3.3 C.7.6.1.1.6): the rule
    `_write_back_nested_pixels` applies to every icon it cannot write.
    Appends `(parent, seq_tag, item)` to `removals` and one STANDARD loss
    per item. The graph is not changed.

    Args:
        ds (pydicom.Dataset): The dataset being built.
        removals (list): Appended to, for the caller's removal by identity.
        losses (list): Appended to with `(scope, detail)`.
        decided (set): `id()` of items already marked for removal; neither
            reported again nor walked into.
        withheld (dict, optional): `{id(item): reason}` for icon items
            whose label could not be written (`_merge_sequences`); each
            is removed under `_withheld_icon_row`, whether or not it
            holds Pixel Data.
    """
    def walk(node, path):
        for elem in list(node):
            if elem.VR != "SQ" or elem.value is None:
                continue
            seq_tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
            for index, item in enumerate(elem.value):
                if id(item) in decided:
                    continue
                step = path + ((seq_tag, index),)
                if seq_tag == ICON_IMAGE_SEQUENCE and withheld \
                        and id(item) in withheld:
                    removals.append((node, elem.tag, item))
                    losses.append(_withheld_icon_row(step, withheld[id(item)]))
                    continue
                if seq_tag == ICON_IMAGE_SEQUENCE and "PixelData" not in item:
                    removals.append((node, elem.tag, item))
                    losses.append((LOSS_SCOPE_STANDARD, (
                        f"Icon Image Sequence item at "
                        f"{_item_path_words(step)} was not exported: it held "
                        f"no Pixel Data, and an icon item's pixel descriptors "
                        f"without its pixels describe no image (PS3.3 "
                        f"C.7.6.1.1.6).")))
                    continue
                walk(item, step)
    walk(ds, ())


def _nested_loader_metadata(geometry, ref, inst) -> dict:
    """The reshape metadata for one nested payload's loader.

    Args:
        geometry (tuple): `nested_item_geometry` of the item resolved at
            export: `(rows, cols, samples, frames, bits,
            pixel_representation)`.
        ref (NestedPixelRef): The payload's sidecar reference, for its
            hash.
        inst (Instance): The carrying instance, for its SOP Instance UID.

    Returns:
        dict: `SidecarPixelLoader` metadata, with no `pixel_dtype`.
    """
    # From the item resolved at export, never from anything stored with
    # the blob: the bytes are about to be written into *that* item. No
    # `pixel_dtype`: the nested float pair is not carried, so a nested
    # payload is always integer.
    rows, cols, samples, frames, bits, pixel_representation = geometry
    return {
        "sop_instance_uid": getattr(inst, "sop_instance_uid", "Unknown"),
        "rows": rows,
        "cols": cols,
        "samples": samples,
        "frames": frames,
        "bits": bits,
        "pixel_representation": pixel_representation,
        "pixel_hash": ref.blob_hash,
    }


#: How every export line and row names an instance that carries no SOP
#: Instance UID. Never its output path: that is
#: `<folder>/Subject_<Patient ID>/...`, and these lines reach the log, the
#: audit table and the compliance report. One spelling, because
#: the worker's failure line and the parent's three report helpers name the
#: same outcome.
_NO_SOP_UID = "an instance with no SOP Instance UID"


@dataclass(frozen=True)
class _ReVr:
    """One private element written under a VR other than its recorded one,
    or collapsed to one value. Tags and VRs only, never the value.
    """
    # Never the value: after a REPLACE of user text, and before it, it is
    # patient-derived.
    tag: str
    within: str
    recorded: Optional[str]
    written: str
    #: The multiplicity collapsed from, for the VM n -> one `UT` case.
    values: Optional[int] = None


#: How many elements `_re_vr_warning` names before counting the rest: a
#: vendor block re-VR'd whole would otherwise be one audit row the length
#: of the block.
_RE_VR_NAMED = 10


def _guard_modality(ctx, ds) -> str:
    """The Modality the worker's image guards judge an instance by.

    `ctx.source_modality`, the source's (`Series.modality` as ingested),
    which no configuration rule reaches (#869). Not the Modality the file
    will carry: since #869 that is the instance's own after the rules, and
    an EMPTY (`''`) or a REPLACE with a code outside `_IMAGE_MODALITIES`
    (`'XX'`) turned "Pixels missing for Image Modality CT" into a CT Image
    Storage file written with no Pixel Data (review of #873). Chosen over
    the instance's attribute because the Series field is what both doors
    already hold beside every instance; `Series.modality` keeps the source
    value under M1, and a user who assigns it is judged by what they set.
    A context built by hand with no source falls back to the written
    value, and to `OT` (an image modality) when that is absent or empty:
    an empty Modality says nothing about what the instance is, so it must
    not read as non-image and wave a pixel-less file through.

    Args:
        ctx (ExportContext): The instance's context.
        ds (pydicom.Dataset): The dataset as merged.

    Returns:
        str: The Modality to judge by.
    """
    if ctx.source_modality:
        return str(ctx.source_modality)
    return str(ds.get("Modality") or "OT")


def _modality_warning(ds) -> Optional[str]:
    """The `WARNING` sentence for a file written with no Modality, or with
    an empty one; None when it carries one.

    Modality (0008,0060) is Type 1 in the General Series module and its
    equivalents (PS3.3 C.7.3.1), so such a file is not conformant. The
    export writes it anyway, because the configuration asked for it
    (#869, owner ruling Q6), and says so.

    Args:
        ds (pydicom.Dataset): The dataset as it will be written.

    Returns:
        Optional[str]: The sentence, or None.
    """
    if "Modality" not in ds:
        state = "absent"
    elif ds["Modality"].value in (None, "") or ds["Modality"].is_empty:
        state = "empty"
    else:
        return None
    return (f"Modality (0008,0060) is {state} in this file: it is Type 1, "
            f"so the file is not conformant to its IOD. It was written as "
            f"the graph holds it: the configuration removed or emptied "
            f"it, or the source carried none.")


def _re_vr_warning(revrs) -> Optional[str]:
    """The one `WARNING` sentence for an instance's re-VR'd private
    elements, or None when there are none.

    One per instance, whatever the syntax. Names at most `_RE_VR_NAMED`
    elements and counts the rest.

    Args:
        revrs (list): `_ReVr` entries collected by `_merge`.

    Returns:
        Optional[str]: The sentence, or None.
    """
    # Whatever the syntax: the value is encoded as the new VR (a US written
    # LO is text, not two bytes), every file the export writes names that
    # VR (Explicit VR Little Endian or JPEG 2000, #1107), and re-ingest
    # records it permanently. The sentence's wording predates #1107, when
    # an uncompressed file named no VR; it is still true and is left as
    # rows already carry it.
    if not revrs:
        return None
    named = []
    for r in revrs[:_RE_VR_NAMED]:
        where = f"({r.tag})" + (f" in {r.within}" if r.within else "")
        recorded = f" recorded {r.recorded}" if r.recorded else ""
        if r.values:
            named.append(f"{where}{recorded} VM {r.values}, written as one "
                         f"{r.written} value")
        else:
            named.append(f"{where}{recorded}, written {r.written}")
    rest = len(revrs) - len(named)
    listed = "; ".join(named) + (f"; and {rest} more" if rest else "")
    return (f"Private element{'s' if len(revrs) > 1 else ''} {listed}. "
            f"Each value is written under a VR that holds it, unchanged: the "
            f"VR recorded at ingest no longer does -- typically after a "
            f"REPLACE -- or a value over 64 characters cannot stay "
            f"multi-valued, and the values are joined with backslashes into "
            f"one, recoverable by splitting. A file written with an explicit "
            f"VR transfer "
            f"syntax names the new VR, and a re-ingest of it records that "
            f"VR in place of the source's.")


@dataclass
class _Built:
    """The dataset an export worker built for one instance (#783).

    What `_build_export_dataset` hands on, to `_serialize_dicom` or to a
    plugin's `write`: the dataset, and what the DICOM serialization reads
    beside it.
    """
    ds: Any
    #: The integer pixel array the dataset's Pixel Data is written from
    #: (after the zones), or None after the float arm and for no pixels.
    arr: Any
    #: The #771 fallback: the frame is written uncompressed under
    #: `use_compression=True`.
    j2k_fallback: bool
    #: What `verify_readback` holds the written file against.
    written_pixels: Any
    written_waveform: Any


#: The top-level tags the encode gate in `_merge` leaves to the worker
#: (#1063). The two SOP UIDs: the file meta repeats each (`_create_ds`), so
#: neither may be dropped from the dataset alone, and a UID the file cannot
#: encode fails the instance before the dataset is built (#1037). The
#: label (0028,0004): over pixels `_write_pixel_geometry` writes it again,
#: and a label over pixels is Type 1, so it is judged after the pixel arms,
#: and only for an instance none of them wrote
#: (`_drop_a_pixel_less_label_the_file_cannot_encode`).
_ENCODED_ELSEWHERE = frozenset({"0008,0016", "0008,0018", "0028,0004"})


def _drop_a_pixel_less_label_the_file_cannot_encode(ds, attributes,
                                                    losses) -> None:
    """Drop a pixel-less instance's top-level (0028,0004) that the file
    cannot encode, under one STANDARD row (#1063, #1078).

    A label without pixels describes nothing, so the closest honest
    output is the file without it (the owner's tie-breaker, ruling of
    2026-11-20 on #1018); before X6 no file was written. `_merge` wrote
    no element and no row for such a label (`_ENCODED_ELSEWHERE`), so this
    row is the tag's only one.

    Args:
        ds (pydicom.Dataset): The dataset being built; edited in place.
        attributes (Mapping): What the instance's top-level merge read.
        losses (list): The worker's rows; appended to.
    """
    try:
        _refuse_text_the_file_cannot_encode(
            "CS", _export_value(attributes.get("0028,0004")))
        return
    except ValueError as exc:
        reason = describe_exception(exc)
    if "PhotometricInterpretation" in ds:
        del ds.PhotometricInterpretation
    losses.append((LOSS_SCOPE_STANDARD,
                   f"Tag 0028,0004 not exported (data loss): {reason}"))


def _holds_a_view(item) -> bool:
    """Whether `item` or an item beneath it holds a `memoryview`, alone or
    as a member of a list or tuple."""
    for each, _path in iter_item_tree(item):
        for value in each.attributes.values():
            if isinstance(value, memoryview) or (
                    isinstance(value, (list, tuple)) and any(
                        isinstance(one, memoryview) for one in value)):
                return True
    return False


def _views_as_bytes(item):
    """A shallow copy of `item` whose attributes, and each nested item's,
    are new dicts holding `bytes` where `item` holds a `memoryview`.

    Every other field is the item's own object (`copy.copy`), so the
    instance's nested pixel references, statuses and recorded VRs travel
    as they are. The live item is never written."""
    clone = copy.copy(item)
    clone.attributes = {
        tag: (bytes(value) if isinstance(value, memoryview)
              else type(value)(bytes(one) if isinstance(one, memoryview)
                               else one for one in value)
              if isinstance(value, (list, tuple)) and any(
                  isinstance(one, memoryview) for one in value)
              else value)
        for tag, value in item.attributes.items()}
    sequences = {}
    for tag, sequence in item.sequences.items():
        copied = entities.DicomSequence(tag=sequence.tag)
        for nested in sequence.items:
            nested_clone = _views_as_bytes(nested)
            nested_clone._parent = clone
            copied.items.append(nested_clone)
        sequences[tag] = copied
    clone.sequences = sequences
    return clone


def _with_views_as_bytes(task: "ExportContext") -> "ExportContext":
    """`task`, or a copy of it whose instance holds `bytes` where the
    instance holds a `memoryview` (#1079, owner ruling Q10 of 2026-11-25).

    `write_tree()` only: `session.export()`'s save refuses a `memoryview`
    first (`persistence._refuse_unstorable`), so none reaches its tasks.
    """
    # - **Before dispatch, in the parent.** On 3.12 the pool pickles a
    #   chunk of ten tasks, and a `memoryview` cannot be pickled: the
    #   whole chunk failed before any worker ran, siblings included,
    #   counted as one failure (`cannot pickle memoryview objects`). On
    #   3.14t the threads read the view itself, and an odd-length one
    #   failed in pydicom's writer. One answer on both needs the parent.
    # - **A copy, never the graph.** On 3.14t the workers read the live
    #   instance, and `set_attr` would move its revision: an export must
    #   not edit what it writes. Only an instance holding a view is
    #   copied; the walk is a type test per value.
    # - **Then the view is `bytes` for every rule after it**: under a
    #   binary VR or the private fallback it is written as its bytes;
    #   under a text VR it takes the rules `bytes` take (#1063, #1078).
    if not _holds_a_view(task.instance):
        return task
    return dataclasses.replace(task, instance=_views_as_bytes(task.instance))


def _build_export_dataset(ctx: ExportContext, losses, corrections,
                          warnings) -> _Built:
    """Build the dataset the DICOM export writes for one instance (#783).

    Every write-side gate is here, and only here: the merge and its
    `gggg,eeee` filter, the nested sidecar payloads and the icon drop, the
    three owner stamps, the de-identification markers, the Type 2 fills,
    the pixels with the configured zones applied to a copy, their
    descriptors, and the waveform samples. Under `ctx.compression="j2k"`
    the integer Pixel Data is left to the encoder. The dataset is what
    `_serialize_dicom` writes, and what a plugin's `write` gets, built with
    no compression.

    Args:
        ctx (ExportContext): The instance and how to write it.
        losses (list): `(scope, detail)` per element lost, appended to.
        corrections (list): INFO notes, appended to.
        warnings (list): `WARNING` sentences, appended to.

    Returns:
        _Built: The dataset and what serialization reads beside it.

    Raises:
        Exception: Whatever refuses the instance; the worker turns it into
            a failed `ExportOutcome`.
    """
    # The lists are the caller's, so that a failure after some of them
    # were appended still reports them, as before the split.
    uid = getattr(ctx.instance, "sop_instance_uid", None)

    # Whether the pixels are encoded, asked once and of the one
    # predicate every other reader of `compression` asks; asking it
    # any other way lets an unknown value skip both the raw write and
    # the encoder and deliver an image with no Pixel Data as `ok`.
    # Inside the `try`: `ExportContext` refuses an unknown value on
    # construction, but a dataclass can be edited afterwards, and
    # that context must fail as its own instance, not take the batch
    # down.
    compressed = _compresses(ctx.compression)
    # The syntax the file will be written under, decided here so the
    # label check judges what is actually being written rather than
    # re-deriving it beside each call. `_create_ds` starts every
    # file at Explicit VR Little Endian and only the compressed path
    # moves it (#1107).
    written_syntax = (str(JPEG2000Lossless) if compressed
                      else str(ExplicitVRLittleEndian))

    inst = ctx.instance
    ds = DicomExporter._create_ds(inst)

    # What `verify_readback` holds the written file against:
    # the array each pixel element is written from, and the waveform
    # bytes. Each is set where its element is written, so an instance
    # that writes none leaves it None and is not decoded.
    written_pixels = None
    written_waveform = None

    # 0. Base Attributes
    #
    # `attributes` is `inst.attributes` with (0028,0004) spelled as a
    # Code String is defined, and it is a copy whenever that
    # changed anything. It is what `_merge` and both
    # `_write_pixel_geometry` calls read, and nothing else: every
    # other reader below stays on `inst.attributes`, the graph.
    attributes, respelled = _label_as_written(inst.attributes)
    if respelled is not None:
        corrections.append(respelled)
    #
    # `revrs` gathers every private element written under a VR other
    # than its recorded one, here and in every sequence item, for one
    # sentence per instance after the merges. The three stamp
    # merges below are standard tags and pass none.
    revrs: List[_ReVr] = []
    own_from = len(losses)
    DicomExporter._merge(ds, attributes, losses,
                         vrs=getattr(inst, 'attribute_vrs', None),
                         revrs=revrs, corrections=corrections,
                         warnings=warnings,
                         encoded_elsewhere=_ENCODED_ELSEWHERE)
    # Before the items are merged, so that an item's own row for the
    # same tag is not deduped against one about to be taken away.
    DicomExporter._take_copies_a_stamp_replaces(
        losses, own_from, ctx.patient_attributes, ctx.study_attributes,
        ctx.series_attributes)
    withheld: Dict[int, str] = {}
    DicomExporter._merge_sequences(ds, inst.sequences, losses,
                                   revrs=revrs, corrections=corrections,
                                   warnings=warnings, withheld=withheld)
    re_vr = _re_vr_warning(revrs)
    if re_vr is not None:
        warnings.append(re_vr)

    # 0b. Nested sidecar payloads, back into the items they came out
    # of. After the merge, because it needs the sequence items
    # the merge just built; here rather than inside `_merge_sequences`
    # so it cannot be reached by an `export_batch` caller separately,
    # and so both export paths get it from the one worker they share.
    _write_back_nested_pixels(ds, inst, ctx, losses, warnings=warnings,
                              corrections=corrections, withheld=withheld)

    # 1. Patient Level. The three stamps go through `_merge_stamp`:
    # one that cannot be written fails the file, rather than export
    # the instance's copy, or no element at all, in its place.
    DicomExporter._merge_stamp(ds, ctx.patient_attributes)

    # 2. Study Level
    DicomExporter._merge_stamp(ds, ctx.study_attributes)

    # 3. Series Level
    DicomExporter._merge_stamp(ds, ctx.series_attributes)

    # 4. The de-identification markers, after every merge and
    # the owner stamps, so they are what the file says last and a
    # source's values are in `ds` to be kept.
    _write_deid_markers(ds, ctx.deid_markers)

    # Study Time is Type 2 (PS3.3 C.7.2.1): present, and empty when
    # unknown. `IODValidator` refuses it **absent**, so a study with
    # no time and an instance with none would fail the export, and a
    # literal would be a fabricated clinical time. Filled
    # here, after every merge, and not in `export_stamp_attributes`:
    # only here is it known whether the instance or the study
    # supplied one, and a stamp of `""` would overwrite a real value.
    if "StudyTime" not in ds:
        ds.StudyTime = ""

    # Every other Type 2 element the IOD table knows, the same way.
    # Type 2 means present, and empty when unknown; an absent KVP or
    # Slice Thickness would fail a CT's export with `[Type 2 Error]`
    # for a file that is conformant the moment the element is written
    # zero-length. The conditions, each of which is the trap:
    #   - after every merge, like Study Time above, so a value the
    #     instance, the study or the series supplied is already in
    #     `ds` and is never overwritten;
    #   - read from `IODValidator`'s own table, so it fills exactly
    #     what `validate` would refuse and invents nothing the
    #     validator does not know -- an OT image gains no KVP;
    #   - never Type 1: an empty Type 1 element is still a refusal,
    #     and a fabricated value would be a lie;
    #   - no row and no note, as for Study Time: the written file is
    #     conformant, and absent and empty say the same thing for
    #     Type 2.
    # Study Time keeps its own fill above: it is unconditional on SOP
    # class, and the table is CT-only, so folding it in would stop
    # filling it on OT and SC files. `dictionary_VR` answers one VR for
    # every tag the table holds today; a table tag whose dictionary VR
    # is ambiguous (`'US or SS'`) would need its own choice here.
    for tag in IODValidator.absent_type2(ds):
        ds.add_new(tag, dictionary_VR(tag), None)

    # Modality is Type 1 and is never filled: a file whose instance
    # holds none (a rule removed or emptied it, or the source had
    # none) is written as it stands, with one `WARNING` row saying
    # the file is not conformant (#869, owner ruling Q6). Per file,
    # as the photometric and ambiguous-VR sentences are: it is a fact
    # about this file's header.
    modality = _modality_warning(ds)
    if modality is not None:
        warnings.append(modality)

    # There is deliberately no `populate_attrs(ds, inst)` here. That
    # is the ingest reader, and pointed at this dataset it writes the
    # merged result back onto the live instance: `add_sequence_item`
    # appends, so every sequence item duplicates per export, every
    # patient/study/series tag lands in `inst.attributes`, and both
    # writes bump `_revision`, so the next save() persists the damage.
    # Under threads (`export_batch()`/`write_tree()`, a free-threaded
    # build's default) the worker holds the live graph. It adds
    # nothing to `ds`. The modality checks below read the *merged*
    # value by asking `ds` directly.

    # Handle Pixel Data
    # If we have modified pixels in memory (redaction), we MUST use them.
    # If they were unloaded, we load them.
    arr = inst.pixel_array

    if arr is None:
        try:
            arr = inst.get_pixel_data()
        except FileNotFoundError:
            # Check Modality to decide if we should fail or proceed
            # Image implementations MUST have pixels.
            # Non-image (SR, PR, KO, DOC) can proceed without.
            #
            # The source's Modality, never the one the file will
            # carry: a rule sets that (`_guard_modality`).
            mod = _guard_modality(ctx, ds)

            # If it claims to be an image but has no pixels, fail hard (Safety)
            if mod in _IMAGE_MODALITIES:
                raise RuntimeError(f"Pixels missing for Image Modality {mod}")

            # Otherwise (SR, etc.), proceed
            arr = None

    # An instance with no pixels whose pixels are held elsewhere (#1097):
    # ingest refuses such a file since 1.1, and an instance a 1.0.x ingest
    # admitted fails here in the same sentence, never the URL, so a
    # reopened store cannot export what ingest now refuses (owner ruling
    # 2026-11-22, Q13b). After the read, never before: a pixel-bearing
    # instance holding a URL keeps the URL's own handling below. In the
    # build half, so a plugin's export fails the same way. The JPIP shape
    # does not reach here: its read raises first, naming the syntax.
    if arr is None and "0028,7fe0" in inst.attributes:
        raise RuntimeError(pixels_elsewhere_words(has_url=True, syntax=None))

    # Resolve the geometry once, here, and use the same answer for the
    # redaction axes and the descriptors written below. It has to
    # happen before the redaction block: getting the axes wrong applies
    # a zone to the wrong region, so the burned-in identifier stays in
    # the exported pixels while the pipeline reports a successful
    # redaction.
    #
    # A ValueError here (the instance declares a SamplesPerPixel no
    # axis of the array can carry) propagates to the except below and
    # becomes ExportOutcome(ok=False): audited, counted in
    # ExportSummary.failed and surfaced by the compliance report,
    # which is where a contradiction belongs.
    geom = resolve_pixel_geometry(arr.shape, inst.attributes) \
        if arr is not None else None
    # No pixel arm will write a label: the one `_merge` wrote is judged
    # here, where that is known (#1063). Nothing after the top-level merge
    # writes (0028,0004) at the top level of a pixel-less dataset, so the
    # merge's value is the one the file would hold.
    if geom is None:
        _drop_a_pixel_less_label_the_file_cannot_encode(
            ds, attributes, losses)

    if arr is not None:
        # Apply redaction zones before any pixel element is written.
        if ctx.redaction_zones:
            # Local import to avoid circular dependency
            from .services import RedactionService

            # Always a copy, whatever the array's writeability. When the
            # worker runs in the caller's process (`export_batch()`
            # under threads, 3.14t's default), `arr` is the caller's own
            # resident array, and zeroing it in place would redact the
            # live graph: a saved array loses the zones at the next
            # `unload_pixel_data()` and an unsaved one carries them into
            # the next save. Copied on every path, processes included:
            # which executor ran must not decide what the caller's array
            # holds afterwards. The cost is one frame-set, transient,
            # and only for an instance with zones. Readback compares
            # against this copy.
            arr = arr.copy()

            # Apply zones
            RedactionService.apply_redaction_to_array(
                arr, ctx.redaction_zones, geometry=geom)

    # Outside both pixel branches: the float branch sits above the
    # integer one and ends with `arr = None`, so a refusal inside the
    # integer branch would let a float array with a guessed geometry
    # export with no Rows, Columns or SamplesPerPixel, all Type 1 in
    # the Floating Point Image Pixel Module (PS3.3 C.7.6.24). Which
    # pixel element carries the bytes has nothing to do with whether
    # the geometry is known.
    #
    # It sits *below* the redaction block rather than above it, which
    # costs one redaction pass on an instance that is about to be
    # refused and buys a source order that still reads
    # resolve -> redact -> write. Nothing between the resolution and
    # here can change `geom`: the redaction block copies the array,
    # which does not change its shape.
    if arr is not None and geom.evidence is GeometryEvidence.GUESSED:
        # The instance, never `ctx.output_path`: this message is the
        # export's `ERROR` row, the report and `ExportError` whole,
        # and the output path is `Subject_<Patient ID>/...`. The same
        # for the float refusal below.
        raise RuntimeError(
            f"Refusing to write instance {uid}: the pixel "
            f"array's shape {tuple(arr.shape)} is ambiguous -- it is "
            f"equally a multi-frame grayscale image and a "
            f"single-frame image with {arr.shape[-1]} samples per "
            f"pixel -- and the instance declares no SamplesPerPixel "
            f"(0028,0002), NumberOfFrames (0028,0008) or "
            f"Rows/Columns to resolve it. Writing it would guess "
            f"the image's geometry, and a recipient cannot tell a "
            f"guess apart from a correct answer.")

    # A frame JPEG 2000 Lossless cannot carry exactly -- 32- and 64-bit
    # integer samples -- is written uncompressed under
    # `use_compression=True`, with an INFO note (#771, owner ruling
    # Q1). It was refused by `_refuse_unencodable_j2k_frame`, which
    # failed the instance, and an export of nothing but such images
    # raised `ExportError`, while `use_compression=False` wrote the
    # same pixels exactly. Decided here, per instance, once the frame
    # and its geometry are known and before any reader of
    # `compressed` or `written_syntax` below, so the label judgement,
    # the raw write and `_finalize_dataset` all see the syntax the
    # file is actually written under.
    #
    # Through `_j2k_encodable`, the guard's own predicate, never a set
    # of widths of its own: the two cannot drift. `itemsize` is what
    # the encoder sees (`bool` is 1, and the encoder views it as
    # `uint8`).
    #
    # Integer frames only. The float arm below already writes native
    # under compression and keeps the batch's `compressed`; folding it
    # in here would change which syntax its label is judged against.
    j2k_fallback = (compressed and arr is not None
                    and arr.dtype.kind != 'f'
                    and not _j2k_encodable(arr.dtype.itemsize,
                                           geom.samples > 1))
    if j2k_fallback:
        compressed = False
        written_syntax = str(ExplicitVRLittleEndian)
        corrections.append(_J2K_FALLBACK_NOTE.format(
            dtype=arr.dtype, bits=arr.dtype.itemsize * 8,
            samples=geom.samples))

    if arr is not None and arr.dtype.kind == 'f':
        # A floating-point array is not Pixel Data, and writing it
        # under (7fe0,0010) does not make it Pixel Data -- it makes a
        # file that reads 1056964608 where the source said 0.5, with
        # BitsAllocated=32 and PixelRepresentation=0 next to it so
        # the result is internally coherent and nothing downstream
        # errors. PS3.5 Section 8.2 -- not A.1, which is the
        # Implicit VR Little Endian Transfer Syntax and says nothing
        # about this -- makes Pixel Data and Float Pixel Data
        # mutually exclusive, which is why the
        # integer element is deleted below rather than merely not
        # written: `_merge` writes whatever `attributes` holds, and
        # a file carrying both is nonconformant however it got that
        # way.
        #
        # Do not refuse to write anything instead: Float Pixel Data is
        # Type 1 in the Floating Point Image Pixel Module (PS3.3
        # C.7.6.24), so a Parametric Map exported with no pixel element
        # at all is invalid. The
        # array is *in hand* at this point -- `get_pixel_data()`
        # re-read it from the source file and pydicom surfaces
        # (7fe0,0008)/(7fe0,0009) through `.pixel_array` -- so the
        # dtype is known and the correct tag is a lookup, not a
        # guess. float32 and float64 round-trip exactly under both
        # implicit and explicit VR.
        #
        # This sits *below* the redaction block, not above it.
        # Zeroing a zone works on a float array as well as an
        # integer one, and writing the bytes before the zones were
        # applied would export the burned-in identifiers this
        # pipeline exists to remove.
        #
        # `itemsize`, not `dtype`, is what selects the tag: it is
        # the property the two DICOM elements are defined by (32-bit
        # and 64-bit IEEE-754). float16 has no DICOM home at any
        # tag, so it is the one arm that still loses the data -- and
        # it takes the same modality decision as a missing source
        # file, because the outcome is the same file. Only a caller
        # handing `set_pixel_data` a float16 array can reach it; no
        # DICOM element decodes to one.
        #
        # Before either float element is written: a multi-sample
        # float instance has no conformant file to become, so it is
        # refused the way a GUESSED geometry is above -- the raise
        # becomes ExportOutcome(ok=False), an ERROR audit row and a
        # REVIEW_REQUIRED grade. The condition names the two arms that
        # write an element; the float16 arm below writes none, so its
        # samples>1 shape takes the DATA_LOSS route rather than a
        # second failure mode.
        #
        # Keyed on the sample count, never on the declared
        # Photometric Interpretation: every declared value is barred
        # identically here. C.7.6.24 and C.7.6.25 enumerate
        # MONOCHROME2 and nothing else, C.7.6.3.1.2 permits
        # MONOCHROME2 only at SamplesPerPixel = 1, and Planar
        # Configuration is in neither module's attribute table --
        # so passing a declared value through would still write a file
        # both modules bar.
        if arr.itemsize in (4, 8) and geom.samples > 1:
            raise RuntimeError(
                f"Refusing to write instance {uid}: the pixels "
                f"are {arr.dtype} and the geometry resolves to "
                f"{geom.samples} samples per pixel, and there is no "
                f"conformant way to write a multi-sample float pixel "
                f"element. The Floating Point and Double Floating "
                f"Point Image Pixel Modules (PS3.3 C.7.6.24, "
                f"C.7.6.25) permit only "
                f"PhotometricInterpretation = MONOCHROME2, which "
                f"C.7.6.3.1.2 restricts to SamplesPerPixel "
                f"(0028,0002) = 1. Correct SamplesPerPixel if the "
                f"declaration is wrong, or export each sample plane "
                f"as its own single-sample instance.")

        # `written_pixels` is taken in each arm that writes an
        # element, and here rather than at the finalize below: this
        # branch ends with `arr = None`, so a capture after it would
        # leave every float export unchecked. The float16 arm
        # writes no element and takes none, so it is not decoded.
        if arr.itemsize == 4:
            ds.FloatPixelData = arr.tobytes()
            ds.BitsAllocated = 32
            written_pixels = arr
        elif arr.itemsize == 8:
            ds.DoubleFloatPixelData = arr.tobytes()
            ds.BitsAllocated = 64
            written_pixels = arr
        else:
            # The source's Modality -- same reason as the
            # missing-pixels check above.
            mod = _guard_modality(ctx, ds)
            if mod in _IMAGE_MODALITIES:
                raise RuntimeError(
                    f"Pixels missing for Image Modality {mod}: a "
                    f"{arr.dtype} pixel array has no DICOM element "
                    f"that can carry it.")
            # Scoped STANDARD: group 7fe0 is even, the same parity
            # rule every other loss row uses. SIGNAL is reserved for
            # the multiplex discard.
            losses.append((
                LOSS_SCOPE_STANDARD,
                f"Pixel data is {arr.dtype} and was not written: no "
                "DICOM pixel element carries it. (7fe0,0008) and "
                "(7fe0,0009) are 32- and 64-bit IEEE-754, and "
                "writing the bytes as (7fe0,0010) Pixel Data would "
                "relabel them as integers. The exported instance "
                "has no pixel data."))

        if "PixelData" in ds:
            del ds.PixelData

        # The *other* float element, too -- the exclusion names four
        # elements and deleting (7fe0,0010) alone closes one direction
        # of it. PS3.5 Section 8.2: "It is not permitted to have
        # more than one of Pixel Data Provider URL (0028,7FE0), Pixel
        # Data (7FE0,0010), Float Pixel Data (7FE0,0008) or Double
        # Float Pixel Data (7FE0,0009) in the top level Data Set."
        # Without it a float32 array on an instance whose `attributes`
        # carry a "7fe0,0009" exports with (7fe0,0008) *and*
        # (7fe0,0009), and pydicom's `pixel_array` refuses the file
        # ("One and only one of ..."). `populate_attrs` skips group
        # 7fe0 at ingest, so it arrives from a hand-built graph or a
        # `set_attr` call.
        #
        # The float16 arm is deliberately outside this: it writes no
        # element at all, so there is nothing here for it to be
        # exclusive *with*, and stripping a "7fe0,0008" `_merge` put
        # on the dataset would be a data-loss action that owes the
        # caller a loss row rather than a conformance correction.
        #
        # The fourth member of the sentence, Pixel Data Provider URL
        # (0028,7FE0), is deleted below in the `itemsize in (4, 8)`
        # arm instead of here, and it is the one member that leaves
        # with a DATA_LOSS row. The asymmetry is *reachability*.
        # `populate_attrs` skips the whole 7fe0 group at ingest, so a
        # second pixel element can only arrive from a hand-built
        # graph -- but (0028,7FE0) has VR UR, is not binary, and
        # survives `populate_attrs`, so it comes straight through an
        # ordinary ingest of a real file that declares one. Deleting a
        # caller's URL removes information the exported file does not
        # otherwise carry, so it owes them a row; deleting a
        # duplicate pixel element is a conformance correction on a
        # file pydicom refuses to read back at all.
        other = {4: "DoubleFloatPixelData",
                 8: "FloatPixelData"}.get(arr.itemsize)
        if other is not None and other in ds:
            del ds[other]

        # The descriptors merged from `attributes` agree with the array
        # only on the ingest path. `attributes` is also whatever a
        # caller last wrote, so without this call a stale Rows/Columns
        # would export a *decodable* file describing a different image
        # (Rows=10 Columns=10 beside 16 floats) -- worse than an absent
        # descriptor, because nothing invites the reader to go back.
        # Rows, Columns
        # and SamplesPerPixel are Type 1 in C.7.6.24 and C.7.6.25
        # exactly as they are in the Image Pixel Module, and
        # PhotometricInterpretation is Type 1 there with Enumerated
        # Value MONOCHROME2.
        #
        # Only on the arms that actually wrote a pixel element. The
        # float16 arm below writes none, so it writes no descriptors
        # -- the same rule `BitsAllocated`'s placement above already
        # follows. BitsAllocated stays out of the helper for that
        # reason too: 32 and 64 are what the two float modules
        # enumerate beside the tag this branch chose, not a width
        # derived from the bytes.
        if arr.itemsize in (4, 8):
            # PS3.5 Section 8.2's *other* sentence: "Bits Stored
            # (0028,0101), High Bit (0028,0102) and Pixel
            # Representation (0028,0103) shall not be present."
            # Deleted rather than merely not written, for the same
            # reason the pixel elements above are: `_merge` has
            # already put whatever `attributes` holds onto `ds`, and
            # `populate_attrs` skips only group 7fe0, so all three
            # arrive from an ordinary ingest of a real Parametric Map.
            # This branch writes none of the three itself.
            #
            # No DATA_LOSS row, and that is the deliberate difference
            # from the Pixel Data Provider URL below. These three
            # carry nothing a recipient can want: PS3.3 C.7.6.24 says
            # they are "not used because the stored pixel values
            # always occupy the entire word" and "always signed", so
            # their content is fixed by the standard rather than by
            # the source file. The same sentence fixes BitsAllocated
            # to 32 or 64, which this branch also overwrites silently
            # -- one sentence, one class of element, one silent action.
            #
            # From `ds`, never from `inst.attributes`: the graph is
            # re-exportable and `SidecarPixelLoader` reads
            # "0028,0103" to reconstruct dtype. Mutating the graph
            # here would be a read-path write and a real loss.
            #
            # Inside this arm rather than at branch level, for the
            # reason the `del ds[other]` above is not: the float16
            # arm writes no pixel element, so nothing there forbids
            # the three. Not inside `_write_pixel_geometry` either --
            # that helper is shared with the integer branch, which
            # *requires* all three, and its contract is "write the
            # descriptors that describe the pixel element just
            # written", not "delete some".
            for kw in ("BitsStored", "HighBit", "PixelRepresentation"):
                if kw in ds:
                    del ds[kw]

            # The fourth direction of the exclusion quoted above.
            # Reachable from an ordinary ingest, unlike the 7fe0
            # members, which is why this one is reported.
            if "PixelDataProviderURL" in ds:
                del ds.PixelDataProviderURL
                losses.append((
                    LOSS_SCOPE_STANDARD,
                    "Pixel Data Provider URL (0028,7fe0) was not "
                    "exported: PS3.5 Section 8.2 permits only one of "
                    "it, Pixel Data (7FE0,0010), Float Pixel Data "
                    "(7FE0,0008) and Double Float Pixel Data "
                    "(7FE0,0009) in the top level Data Set, and this "
                    "instance's pixels were written under "
                    "(7fe0,0008)/(7fe0,0009). The URL named pixel "
                    "data held elsewhere; the exported file carries "
                    "its own."))

            _write_pixel_geometry(ds, geom, attributes,
                                  float_element=True,
                                  syntax_uid=written_syntax,
                                  warnings=warnings,
                                  corrections=corrections)

        arr = None

    if arr is not None:
        # MEMORY OPTIMIZATION:
        # If compression is requested, DO NOT convert to bytes here.
        # Pass the numpy array to _finalize_dataset -> _compress_j2k directly.
        # Only set PixelData if NOT compressing.

        if not compressed:
            ds.PixelData = arr.tobytes()

        # The second of PS3.5 Section 8.2's three reachable
        # directions -- the float branch above carries the first and
        # the third. The section is 8.2, "Native or Encapsulated
        # Format Encoding"; A.1 is the Implicit VR Little Endian
        # Transfer Syntax and says nothing about which pixel elements
        # may coexist.
        #
        # An instance carrying a (7fe0,0008) of its own in
        # `attributes` -- `_merge` writes whatever it holds -- would
        # otherwise leave with *both* pixel elements, which pydicom
        # itself refuses to decode: "One and only one of 'Pixel Data',
        # 'Float Pixel Data' or 'Double Float Pixel Data' may be
        # present".
        #
        # `populate_attrs` skips the whole 7fe0 group at ingest, so
        # this arrives only from a hand-built graph or a `set_attr`
        # call -- the same reachability class the float16 arm above
        # already serves, and not dead code.
        for kw in ("FloatPixelData", "DoubleFloatPixelData"):
            if kw in ds:
                del ds[kw]

        # And the fourth member of the same sentence: Pixel Data
        # Provider URL (0028,7FE0). It is the only one of the four that
        # reaches here from an ordinary ingest -- VR UR, not binary,
        # and `populate_attrs` skips only group 7fe0 -- so it is the
        # only one whose removal takes a caller's value with it, and it
        # leaves with a DATA_LOSS row rather than in silence. Scoped
        # STANDARD: group 0028 is even, the parity rule every other
        # loss row uses; a STANDARD loss does not by itself move
        # `validation_status`.
        #
        # The gate is this `arr is not None` block, not
        # `"PixelData" in ds`: when `compressed` the worker
        # never assigns `ds.PixelData` at all -- `_finalize_dataset`
        # compresses from the array -- so a membership test would let
        # the URL survive every compressed export. Do not "simplify"
        # it into one.
        if "PixelDataProviderURL" in ds:
            del ds.PixelDataProviderURL
            losses.append((
                LOSS_SCOPE_STANDARD,
                "Pixel Data Provider URL (0028,7fe0) was not "
                "exported: PS3.5 Section 8.2 permits only one of it, "
                "Pixel Data (7FE0,0010), Float Pixel Data "
                "(7FE0,0008) and Double Float Pixel Data "
                "(7FE0,0009) in the top level Data Set, and this "
                "instance's pixels were written under (7fe0,0010). "
                "The URL named pixel data held elsewhere; the "
                "exported file carries its own."))

        _write_pixel_geometry(ds, geom, attributes,
                              float_element=False,
                              syntax_uid=written_syntax,
                              warnings=warnings,
                              remedy=(_PHOTOMETRIC_J2K_FALLBACK
                                      if j2k_fallback else None),
                              corrections=corrections)

        # Derived from the array, never read from `attributes`, as Rows
        # and SamplesPerPixel are: `ds.PixelData = arr.tobytes()` is
        # three lines above, and a declared width that disagrees with
        # `itemsize` cannot be honoured by the bytes being written.
        #
        # Reconciled here, where the bytes are produced, and not on the
        # read path: a read must not write. `SidecarPixelLoader`
        # buckets dtype as `uint16 if bits > 8 else uint8`, so every
        # declared value outside {8, 16} reaches here disagreeing with
        # the array; a binary Segmentation (BitsAllocated=1) written as
        # 1-bit beside 8-bit bytes reads back as a different image.
        #
        # BitsStored is held against the array too, by `_stored_width`:
        # a declared width every sample fits is written as declared, and
        # otherwise, or when none was declared, the array's own width is.
        #
        # HighBit is BitsStored - 1, always, and never the declared
        # value. The array holds right-aligned values, so its most
        # significant stored bit is BitsStored - 1 whatever the
        # source said; a declared 12/15 written beside them claims
        # left-aligned samples the bytes do not hold. A HighBit
        # declared with no BitsStored is the same claim.
        #
        # A rewrite of the declared BitsStored is handed back on
        # `corrections`, not logged here: this is usually a spawned
        # worker whose `isocenter` logger has no handler, and the
        # parent logs it (`_report_export_corrections`). `ds` only,
        # never `inst`, for the reason the float arm above gives.
        #
        # PixelRepresentation is the array's own signedness too. It
        # does not constrain how many bytes `tobytes()` emits, but it
        # decides what every reader makes of them: `int16 [-1, -2, -3]`
        # declared 0 reads back 65535, 65534, 65533 uncompressed, and
        # `uint16 65535` declared 1 reads back -1. `set_pixel_data()`
        # writes this tag from `dtype.kind` on the graph side, and
        # `_readback_pixel_mismatch` treats the array as the truth and
        # this element as what is wrong about it.
        #
        # `kind == 'i'` and not `kind != 'u'`: `bool` arrives here as
        # `'b'` -- the `view(np.uint8)` that widens a mask for the
        # encoder is inside `_compress_j2k`, below this -- and a mask
        # is unsigned.
        ds.BitsAllocated = arr.itemsize * 8
        ds.BitsStored, widened = _stored_width(arr, inst.attributes)
        ds.HighBit = ds.BitsStored - 1
        corrections.extend(_width_notes(
            widened, declared_int(inst.attributes, "0028,0102"),
            ds.BitsStored, ds.HighBit))
        ds.PixelRepresentation = 1 if arr.dtype.kind == "i" else 0
        declared_representation = declared_int(inst.attributes,
                                               "0028,0103")
        if (declared_representation is not None
                and declared_representation != ds.PixelRepresentation):
            # Read by `declared_int`, the one lenient-free reading of
            # a declared descriptor: `[1]` is *not* unwrapped, though
            # pydicom would unwrap it for a US element. A second, more
            # lenient reading of one descriptor is how two answers
            # start to disagree.
            #
            # Nothing declared is not a correction of anything, so
            # the note is guarded on the declaration and not on the
            # value alone.
            corrections.append(
                f"PixelRepresentation {declared_representation} "
                f"({_SIGNEDNESS.get(declared_representation, _UNDEFINED_SIGNEDNESS)})"
                f" is not the signedness of {arr.dtype} samples; written "
                f"with PixelRepresentation {ds.PixelRepresentation} "
                f"({_SIGNEDNESS[ds.PixelRepresentation]}), the array's "
                f"own")

    # Waveform samples never reach `attributes` -- populate_attrs
    # routes (5400,1010) to the sidecar at every depth, whatever
    # its size -- so the rebuilt dataset carries a complete Waveform
    # Sequence (channel definitions, sampling frequency, sample count)
    # with no signal in it unless they are put back here.
    #
    # The sidecar's bytes are written back verbatim rather than
    # re-encoded from the decoded array, because nothing in this
    # pipeline mutates waveform samples -- unlike pixels, which
    # redaction burns into a few lines above. A re-encode could
    # therefore only lose: it would have to undo the int16 rebasing
    # `decode_samples` applies to US, and any slip there shifts every
    # value by 32768 while (5400,1006) still says "US". Copying the
    # original bytes makes that mismatch structurally impossible
    # rather than merely tested against.
    #
    # Little-endian, whatever the source: ingest converts a big-endian
    # source's samples by Waveform Bits Allocated before they reach the
    # sidecar (`_stored_byte_order`), and that is why writing them
    # back verbatim under a little-endian syntax is right.
    if "WaveformSequence" in ds and len(ds.WaveformSequence) > 0:
        w_raw = inst.get_waveform_bytes()
        if w_raw:
            # Only group 0 is ingested, so only group 0 can be
            # written -- and by the time the graph gets here it is the
            # only item there is, because `ingest_worker` drops the
            # items whose samples it discarded. Indexing [0] is
            # therefore exhaustive, not a choice among items: writing
            # samples onto one item of several would leave the rest
            # declaring a Type 1 element they do not carry.
            ds.WaveformSequence[0].WaveformData = w_raw
            written_waveform = w_raw
        else:
            # A Waveform Sequence that is structurally plausible and
            # empty must not be written in silence; reachable from a
            # source that never carried samples.
            #
            # The export side of the same loss ingest records, so it
            # rides the same channel. Only the empty-samples case: the
            # multiplex-group loss is reported at ingest and is not
            # re-reported here.
            #
            # Scoped STANDARD: what is missing is Waveform Data
            # (5400,1010), an even group, and unlike the ingest-side
            # multiplex loss (scoped SIGNAL) nothing was discarded by
            # this pipeline. This branch is
            # reachable only from a source that never carried
            # samples, so the export is not smaller than the
            # acquisition; it is the acquisition, said out loud.
            losses.append((
                LOSS_SCOPE_STANDARD,
                "Waveform Sequence present but no samples are available "
                "to export; the written file will describe a waveform it "
                "does not contain."))

    # No underscore-key cleanup here, deliberately. `_merge` drops
    # every `_`-prefixed bookkeeping key (`_ISOCENTER_REDACTION_HASH`,
    # `_ISOCENTER_SOURCE_SOP_UID`) before `ds` ever sees it, so there
    # is nothing to delete -- and asking a pydicom Dataset about a
    # string that is neither a tag nor a keyword emits a UserWarning
    # on the *caller's* stream, once per exported instance, because
    # this package installs no global filter. A defensive
    # `if key in ds: del` reintroduces that noise and guards nothing.

    # The integer branch's pixel element is written from `arr`, as
    # bytes above or by the encoder inside `_finalize_dataset`, so
    # this is the array the readback holds the file against.
    # After the redaction block and the geometry, and a reference,
    # not a copy. `arr` is None here after the float branch, which
    # took its own capture, and for an instance with no pixels.
    if arr is not None:
        written_pixels = arr
    return _Built(ds, arr, j2k_fallback, written_pixels, written_waveform)


def _serialize_dicom(built: _Built, ctx: ExportContext, losses, corrections,
                     warnings) -> None:
    """Write `built` as a DICOM file at `ctx.output_path` (#783).

    The conformance and delivery half of the export worker: compression
    and the IOD check (`_finalize_dataset`), the notes about the label as
    written, the rows about the source's own claims
    (`_check_source_claims`, which a plugin's path runs too), Encapsulated
    Document Length, the long-value relabelling, then the temporary write,
    `verify_readback` and the rename. Nothing here is a privacy gate: those are all in
    `_build_export_dataset`, which a plugin's dataset goes through too.

    Args:
        built (_Built): What `_build_export_dataset` returned.
        ctx (ExportContext): The instance and how to write it.
        losses (list): Appended to.
        corrections (list): Appended to.
        warnings (list): Appended to.

    Raises:
        Exception: Whatever refuses the file. No file is left under its
            real name.
    """
    ds, arr, j2k_fallback = built.ds, built.arr, built.j2k_fallback
    written_pixels = built.written_pixels
    written_waveform = built.written_waveform
    inst = ctx.instance

    # Validate & Save
    #
    # The per-instance answer, not `ctx.compression`: after a #771
    # fallback, handing the batch's `"j2k"` on would send the frame to
    # the encoder, whose guard refuses it again. A float frame and a
    # pixel-less file keep the batch value, as before.
    declared_label = ds.get("PhotometricInterpretation")
    ds = DicomExporter._finalize_dataset(
        ds, None if j2k_fallback else ctx.compression, pixel_array=arr)
    # The encoder wrote a `YBR_ICT` source `YBR_RCT` (#1080). INFO on
    # `corrections`, no row: the label is the exporter's name for the
    # codestream it wrote, as a respelling is.
    if (declared_label == "YBR_ICT"
            and ds.get("PhotometricInterpretation") == "YBR_RCT"):
        corrections.append(_YBR_ICT_RELABEL_NOTE)

    # A limit of ours, not a defect in the data: a
    # 16-bit or signed 8-bit YBR_FULL file is conformant and is
    # written, and this library cannot read it back -- pydicom's
    # colour conversion takes unsigned 8-bit samples only. Keyed on
    # the samples' dtype, the predicate pydicom itself applies and the
    # one the readback's second decode is gated on, not on
    # BitsAllocated: int8 is BitsAllocated 8, and a `> 8` key would
    # leave it silent. INFO on `corrections`, no row. After
    # `_finalize_dataset` and off `ds`, so the label is the written
    # one (`YBR_FULL_422` is already `YBR_FULL`) and a JPEG 2000 file,
    # which keeps `YBR_FULL` (`_compress_j2k` case 3), is covered in
    # the same words. Keyed on the integer arm having written, rather
    # than on `"PixelData" in ds`: a float arm cannot carry a colour
    # label at all.
    if (written_pixels is not None and written_pixels.dtype.kind != "f"
            and _written_photometric(ds.get("PhotometricInterpretation"))
            in _PYDICOM_CONVERTS
            and not _pydicom_converts_samples_of(written_pixels.dtype)):
        corrections.append(
            f"PhotometricInterpretation "
            f"{_written_photometric(ds.PhotometricInterpretation)} at "
            f"BitsAllocated {ds.BitsAllocated} and PixelRepresentation "
            f"{ds.get('PixelRepresentation', 0)} is written as declared, "
            f"and this library cannot read such a file back: "
            f"pydicom's colour conversion takes unsigned 8-bit samples "
            f"only.")

    # A limit of a reader, not of the file: pydicom's Pillow
    # plugin refuses every JPEG 2000 codestream above 8 bits with more
    # than one sample ("Pillow cannot decode 16-bit multi-sample data
    # correctly", pydicom 3.0.2 pixels/decoders/pillow.py), because
    # Pillow narrows such data to 8 bits. The file is conformant and
    # exact: this library and pydicom with pylibjpeg-openjpeg read it
    # back sample for sample. INFO on `corrections`, no row, as the
    # YBR note above -- a WARNING would grade a correct file
    # REVIEW_REQUIRED.
    # Keyed on the file as written (its syntax, width and sample
    # count), after `_finalize_dataset`, so a pixel-less file (it
    # stays native) and an icon (always raw) cannot reach it; not on
    # `written_syntax`, which says JPEG 2000 for a pixel-less file
    # too. `> 8` rather than `== 16` because that is Pillow's
    # predicate: `jpeg2k_encode` writes the container width as the
    # precision, and a later widening of `_J2K_ENCODABLE_FRAMES` must
    # not go silent. Not for a label pydicom converts
    # (`_PYDICOM_CONVERTS`): a 16-bit YBR_FULL file gets the YBR
    # note above, and that note is the true one -- no reader here, this
    # library included, converts 16-bit YBR -- so this note, which
    # says this library reads the file back, would be false beside it.
    if (written_pixels is not None
            and str(ds.file_meta.TransferSyntaxUID)
            == str(JPEG2000Lossless)
            and int(ds.BitsAllocated) > 8
            and int(ds.SamplesPerPixel) > 1
            and _written_photometric(ds.get("PhotometricInterpretation"))
            not in _PYDICOM_CONVERTS):
        corrections.append(_PILLOW_J2K_NOTE.format(
            bits=int(ds.BitsAllocated), samples=int(ds.SamplesPerPixel)))

    # The rows about the source's own claims (owner ruling Q-B on #783),
    # shared with a plugin's path. Here, after `_finalize_dataset`, so the
    # label and the syntax judged are the ones this file is written with.
    _check_source_claims(ds, written_pixels, inst, losses, warnings,
                         check_iod=False)

    # Encapsulated Document Length follows the document this file
    # carries (#757). After every merge and the finalize, so it reads
    # the bytes that will be written.
    _encapsulated_document_length(ds, corrections)

    # A value too long for its VR's 2-byte Explicit VR length is
    # written `UN`, and said (#692). After the ambiguous VRs are
    # resolved, so every VR it weighs is concrete. Unconditionally:
    # every file this worker writes is Explicit VR Little Endian or
    # JPEG 2000 Lossless (#1107), and both state each VR with the
    # same length fields. Were an Implicit VR write ever added back,
    # it would need this gated on the syntax again, and #921's
    # Implicit VR sentence (every private element weighed) restored.
    #
    # First, a private value this library's own ingest would drop is
    # said (#921), while each element still has the VR `_merge` gave
    # it.
    _said_dropped_on_re_ingest(ds, corrections)
    _relabel_long_short_length_values(ds, corrections)

    # Ensure dir exists (race safe)
    os.makedirs(os.path.dirname(ctx.output_path), exist_ok=True)

    # Write under a temporary name and rename into place only once
    # the write has finished. `save_as` creates the file first and
    # streams elements into it in ascending tag order, so a raise
    # part-way would leave a *readable* partial under the real
    # name: `dcmread` accepts a dataset that simply stops, and
    # Pixel Data (7FE0,0010) is written last, so the element most
    # often missing would be the largest and the least visible.
    # The temp lives in the destination directory because that is
    # what keeps the rename atomic -- same filesystem, one
    # directory-entry swap.
    #
    # The cleanup is here, in the worker, because this is the only
    # frame that knows a write started and did not finish -- and the
    # worker is always a subprocess (`_run_export_batch` recycles
    # them every 25 tasks), so it cannot lean on parent state. The
    # pid suffix keeps recycled and concurrent workers off each
    # other's temp files. A worker killed outright can still orphan
    # one `.tmp`; that residue is what atomicity costs, and what
    # cannot exist is a partial under a name a recipient trusts.
    #
    # The thread's id beside the pid (#1020): `write_tree()`'s
    # workers are threads of one process on a free-threaded build,
    # and under `ISOCENTER_FORCE_THREADS`. With the pid alone, two
    # instances sharing a UID had one temp name, and two whose names
    # the volume folds (`SOPa`, `SOPA`) had one temp file: measured
    # on 3.14t, the loser of the rename raised `ENOENT`. Two threads
    # alive at once never share an id.
    tmp_path = (f"{ctx.output_path}.{os.getpid()}."
                f"{threading.get_ident()}.tmp")
    try:
        try:
            ds.save_as(tmp_path, enforce_file_format=True)
        except Exception:
            # Owner ruling Q3 (2026-11-25, #1063): a file pydicom's
            # writer refuses is named by its elements, in this library's
            # words. Only `save_as`: a readback failure has words of its
            # own, and is not the writer's.
            refused = _elements_the_writer_refuses(ds)
            if not refused:
                raise
            raise ValueError(
                f"pydicom's writer refused {', '.join(refused)}; the file "
                f"is not written") from None
        # Before the rename, so a file that fails verification is
        # never published under its real name -- see
        # `_verify_readback`.
        if ctx.verify_readback:
            _verify_readback(tmp_path, ds, written_pixels,
                             written_waveform)
        os.replace(tmp_path, ctx.output_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass  # save_as raised before creating it
        raise


#: Pixel elements are never trial-written by `_elements_the_writer_refuses`:
#: the writer does not refuse them for their text, and one may be gigabytes.
_NOT_TRIAL_WRITTEN = frozenset({0x7FE00008, 0x7FE00009, 0x7FE00010})


def _elements_the_writer_refuses(ds) -> List[str]:
    """Name every element pydicom's writer refuses, or `[]`.

    Each element of `ds.file_meta` and `ds`, in tag order, is written
    alone into memory (Explicit VR Little Endian, the dataset's character
    sets). A sequence that fails is descended into, and its innermost
    refused elements are named; a sequence none of whose elements fails
    alone is named itself. Never raises: a probe that fails answers `[]`,
    and the caller re-raises the writer's own error.

    Args:
        ds (pydicom.Dataset): The dataset `save_as` refused.

    Returns:
        list: `gggg,eeee` at the top level, `(gggg,eeee) > gggg,eeee` in an
        item (outermost first, the spelling of `_merge`'s DS and IS rows),
        and `gggg,eeee in the file meta`.
    """
    # Why (#1063, owner ruling Q3). pydicom's writer re-raises every
    # refusal as `type(exc)(f"With tag {tag} got exception: {exc}\n{tb}")`
    # (`tag_in_exception`): the words after `got exception:` are pydicom's
    # or the interpreter's, may quote a value, and for a
    # `UnicodeEncodeError` the re-raise itself fails, leaving `TypeError:
    # function takes exactly 5 arguments (1 given)`, which names nothing.
    #
    # - **pydicom internals** (`write_data_element`, `DicomBytesIO`), under
    #   the `pydicom<4.0` cap. Not a new dependency: the relabelling of
    #   long values already calls `write_data_element`. Pinned by
    #   `test_the_pydicom_internals_the_bunch_relies_on_are_as_measured`.
    # - **Only on the failure path**, so a file that is written costs
    #   nothing. The 2026-10-11 ruling that keeps pydicom's sentence for a
    #   pixel-description element refused at decode is untouched: there
    #   the sentence names the element, here it named nothing.
    # - **A plugin is not covered**: it writes its own way. The gate in
    #   `_merge` covers it for every element `_merge` writes.
    try:
        from pydicom.charset import convert_encodings
        from pydicom.filebase import DicomBytesIO
        from pydicom.filewriter import write_data_element

        encodings = convert_encodings(
            ds.get("SpecificCharacterSet", None) or "ISO_IR 6")

        def fails(elem) -> bool:
            fp = DicomBytesIO()
            fp.is_little_endian, fp.is_implicit_VR = True, False
            try:
                write_data_element(fp, elem, encodings)
            except Exception:  # pylint: disable=broad-except
                return True
            return False

        def walk(dataset, within) -> List[str]:
            named: List[str] = []
            for elem in dataset:
                if elem.tag in _NOT_TRIAL_WRITTEN or not fails(elem):
                    continue
                tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
                inner: List[str] = []
                if elem.VR == "SQ" and elem.value is not None:
                    path = (f"{within} > ({tag})" if within else f"({tag})")
                    for item in elem.value:
                        for name in walk(item, path):
                            if name not in inner:
                                inner.append(name)
                if inner:
                    named.extend(inner)
                else:
                    named.append(f"{within} > {tag}" if within else tag)
            return named

        meta = getattr(ds, "file_meta", None)
        found = [f"{name} in the file meta"
                 for name in (walk(meta, "") if meta is not None else [])]
        return found + walk(ds, "")
    except Exception:  # pylint: disable=broad-except
        return []


def _check_source_claims(ds, written_pixels, inst, losses, warnings, *,
                         check_iod):
    """The rows about the source data's own claims, for both paths (#783).

    Owner ruling Q-B (2026-11-21): the `WARNING` and `DATA_LOSS` rows that
    report on the source data are written for a plugin export too. They
    are the pixel-less file's label, the label fallback, and the ambiguous
    VRs, which this also resolves on `ds`. The DICOM serializer calls this
    after `_finalize_dataset`; the plugin path calls it on the built
    dataset, which is never compressed, just before `write()`.

    Args:
        ds (pydicom.Dataset): The dataset as it will be written or handed.
        written_pixels (Optional[np.ndarray]): What the pixel arm wrote;
            None when no pixel arm ran.
        inst (Instance): The instance.
        losses (list): Appended to.
        warnings (list): Appended to.
        check_iod (bool): Also check the IOD and say what it lacks as a
            `WARNING`. For a plugin only: the DICOM serializer checks it
            in `_finalize_dataset` and fails the file instead, because it
            will not write a file that does not conform. A plugin writes
            its own format, so its instance is handed over and the gap
            is said.
    """
    if check_iod:
        errs = IODValidator.validate(ds)
        if errs:
            warnings.append(
                f"The dataset does not conform to its IOD: {errs}. A DICOM "
                f"export of this instance fails with this list; the "
                f"exporter was handed it as it is.")

    # The third arm's label judgement: a file with no pixel
    # element never reaches `_write_pixel_geometry`, which judges the
    # other two. After `_finalize_dataset`, because the syntax judged
    # has to be the one in `ds.file_meta` -- a pixel-less file stays
    # native under `compression="j2k"`, where `written_syntax` says
    # JPEG 2000 -- and before `save_as`, so the sentence rides the
    # outcome of the file it describes. An `IODValidator` refusal
    # raises first and the instance fails with its own ERROR, which is
    # the right order: a warning describes a file that was written.
    #
    # Keyed on the arm -- no pixel arm set `written_pixels`, which is
    # exactly "`_write_pixel_geometry` was not called". That is also
    # exactly "no pixel element is in the file": only None and `"j2k"`
    # reach the integer arm, and each writes the element (the raw
    # bytes, or the encoder), so the arm that set `written_pixels`
    # always wrote one. Keep the key on the arm regardless: the arm is
    # what decides which of the two label judgements ran.
    if written_pixels is None:
        warning = _pixel_less_label_warning(ds)
        if warning is not None:
            warnings.append(warning)

    # The fallback's WARNING for the top-level label, here and not
    # where the label was respelled: it says what the file holds, and
    # over pixels the resolver may have written another label since
    # (one sample is `MONOCHROME2` whatever was declared), so it is
    # read against `ds` as it now stands.
    label = ds.get("PhotometricInterpretation")
    fell_back = _label_fallback_warning(
        inst.attributes,
        in_file=[] if label is None
        else list(label) if isinstance(label, MultiValue) else [label])
    if fell_back is not None:
        warnings.append(fell_back)

    # Every ambiguous VR gets a concrete arm here, while the dataset
    # is complete and before `save_as` asks the same question and
    # fails the file over it. `save_as` asks again and finds nothing
    # left to decide, so a file pydicom could already resolve is
    # written byte for byte as pydicom alone would write it.
    _resolve_ambiguous_vrs(ds, losses, warnings)


def _write_through_plugin(ds, ctx: ExportContext) -> Optional[str]:
    """Hand the built dataset to the plugin class on `ctx.writer` (#783).

    Called in the export worker, after the refusal and the build. The
    plugin gets the dataset, an `ExportItem` and the export folder, and
    never the session.

    Args:
        ds (pydicom.Dataset): What `_build_export_dataset` built.
        ctx (ExportContext): The instance, carrying the plugin class, its
            options, the folder and the item's fields.

    Returns:
        Optional[str]: The path the plugin wrote, or None for an instance
        it wrote nothing for.

    Raises:
        TypeError: When `write` returns anything other than a `str` or
            None. Whatever `write` raises.
    """
    item = ExportItem(sop_instance_uid=ctx.instance.sop_instance_uid,
                      folder_names=tuple(ctx.folder_names or ()),
                      patient_id=ctx.exported_patient_id)
    writer = ctx.writer
    path = writer().write(ds, item, ctx.export_folder, **ctx.writer_options)
    if path is not None and not isinstance(path, str):
        raise TypeError(
            f"{writer.__module__}.{writer.__qualname__}.write() returned a "
            f"{type(path).__name__}; it returns the path of the file it "
            f"wrote, as a str, or None when it wrote nothing for the "
            f"instance.")
    return path


#: The two SOP UIDs: the instance's field, and the element the dataset
#: is merged from. `(0008,0016)` and `(0008,0018)`, in tag order.
_SOP_UIDS = (("SOP Class UID", "0008,0016", "sop_class_uid"),
             ("SOP Instance UID", "0008,0018", "sop_instance_uid"))


def _refuse_a_sop_uid_the_file_cannot_encode(inst) -> None:
    """Refuse an instance whose SOP Class or SOP Instance UID holds text a
    UI cannot hold (#1037, owner ruling Q2 of 2026-11-25).

    Both the field (`inst.sop_class_uid`, `inst.sop_instance_uid`) and the
    attribute (`(0008,0016)`, `(0008,0018)`) are asked: the file meta is
    written from the fields, the dataset's elements from the attributes,
    and `set_attr` writes the attribute alone.

    Raises:
        ValueError: Naming the element, never a character or the value.
    """
    # Not the per-element gate in `_merge`: the file meta repeats each
    # UID (`_create_ds`), so the element cannot be dropped alone, and a
    # file written with a file meta but no SOP element would not be a
    # DICOM file. Before X6 the whole file failed inside `dcmwrite` with
    # `TypeError: function takes exactly 5 arguments (1 given)`: pydicom's
    # `tag_in_exception` cannot rebuild a `UnicodeEncodeError` from one
    # string. #1037 put that on the parent's unpickle; it was measured in
    # the worker, and under threads, on both interpreters. `_merge` leaves
    # both tags alone (`_ENCODED_ELSEWHERE`), because this has run.
    for name, tag, field in _SOP_UIDS:
        for value in (getattr(inst, field, None), inst.attributes.get(tag)):
            try:
                _refuse_text_the_file_cannot_encode("UI", _export_value(value))
            except ValueError:
                raise ValueError(
                    f"{name} ({tag}) holds text that a UI cannot hold, and "
                    f"the file meta repeats it; the file is not "
                    f"written") from None


def _export_instance_worker(ctx: ExportContext) -> "ExportOutcome":
    """
    Worker function to export a single instance.

    Reconstructs a pydicom Dataset from the ExportContext (Instance + Attributes)
    and saves it to disk. Handles optional compression (JPEG2000).

    The file is written under a temporary name in the destination
    directory and renamed into place only once the write (and, with
    `ctx.verify_readback`, the readback) has succeeded, so a failed write
    leaves no file under the real name. Never raises for a failed
    instance: the failure is returned.

    Args:
        ctx (ExportContext): The context/request for export.

    Returns:
        ExportOutcome: the write's result, plus any elements lost on the
        way out, descriptor corrections and warnings for the parent
        to log and audit; `ok=False` with `error` set when the
        instance could not be written.
    """
    losses: List[Tuple[str, str]] = []
    corrections: List[str] = []
    warnings: List[str] = []
    uid = getattr(ctx.instance, "sop_instance_uid", None)
    handed = False

    try:
        # Refused where the context was built (`export_output_path`), and
        # raised here so that the instance fails the way every other
        # does: one `ExportOutcome`, one `ERROR` row, one entry in
        # `failures`, counted in "of N planned". First, before anything
        # reads `ctx.output_path`, which is `""` for it.
        if ctx.refusal is not None:
            raise ctx.refusal
        # After #1019's refusal (a UID that cannot name the file answers
        # first) and before the dataset is built (#1037).
        _refuse_a_sop_uid_the_file_cannot_encode(ctx.instance)

        built = _build_export_dataset(ctx, losses, corrections, warnings)
        # A plugin gets the dataset the DICOM export would write and writes
        # it its own way (#783); the built-ins serialize it as DICOM. The
        # outcome is the same shape either way, so the parent's rows,
        # summary and order serve both.
        if ctx.writer is not None:
            _check_source_claims(built.ds, built.written_pixels,
                                 ctx.instance, losses, warnings,
                                 check_iod=True)
            # Set before the call: a `write()` that raises may already
            # have written what it was handed (owner ruling Q-A).
            handed = True
            output_path = _write_through_plugin(built.ds, ctx)
        else:
            _serialize_dicom(built, ctx, losses, corrections, warnings)
            output_path = ctx.output_path
        return ExportOutcome(ok=True, output_path=output_path,
                             sop_instance_uid=uid, losses=losses,
                             corrections=corrections,
                             warnings=warnings,
                             position=getattr(ctx, "position", None),
                             handed=handed)
    except Exception as e:
        # Do not raise, as it aborts the entire parallel batch.
        # Report the failure back for the parent to count and raise on.
        # The stderr line is a best-effort rendering: the returned
        # `ExportOutcome` carries the same fact to `ExportSummary`, an
        # ERROR audit row and `write_tree`'s `RuntimeError`.
        #
        # The console line names the instance, not `ctx.output_path`, and
        # spells the exception without its path: the output path is
        # `Subject_<Patient ID>/...`, and an OSError's text repeats it.
        # The parent's `ERROR` row, `_report_export_failures`', has the
        # same shape, and both spell the reason with
        # `_export_failure_reason`, which also leaves out the traceback
        # pydicom's writer puts in its message (#1053), and the cause,
        # which the parent's pickled copy no longer holds (#1083).
        named = f"instance {uid}" if uid else _NO_SOP_UID
        # Through `printable` (#1021): a UID or a reason holding ESC runs
        # as an escape sequence in the terminal that prints this line.
        print(printable(f"ERROR: Export failed for {named}: "
                        f"{_export_failure_reason(e)}"), file=sys.stderr)
        return ExportOutcome(ok=False, output_path=ctx.output_path,
                             sop_instance_uid=uid, losses=losses,
                             corrections=corrections,
                             warnings=warnings, error=e,
                             position=getattr(ctx, "position", None),
                             handed=handed)


class _J2kFrameRefusal(RuntimeError):
    """A frame this project cannot compress and read back honestly.

    A `RuntimeError` subclass, so the export worker and every caller
    handle it exactly as any other `Compression failed` error -- the
    exception type, the `ExportError`, the `wrote 0 of N` and the empty
    output directory are the same; only the sentence differs.
    """
    # A distinct type for one reason: so `_compress_j2k`'s outer handler
    # can re-raise it instead of wrapping it into
    # `Compression failed: <our own sentence>`.


#: The frames this project can compress **and read back**, keyed on
#: `(itemsize, multi-sample)`. End to end -- ingest, export, read back,
#: compare against the literal:
#:
#: | itemsize | samples 1 | samples 3 |
#: | --- | --- | --- |
#: | 1 (`uint8`, `int8`) | exact | exact |
#: | 2 (`uint16`, `int16`) | exact | exact, read back through `imagecodecs` |
#: | 4, 8 | refused, see below | refused, see below |
#:
#: A **positive** rule, because neither the codec's refusals nor the
#: encoder's exactness marks the boundary of what is safe to write:
#: 32-bit encodes *silently* to 25 bits, so a deny-list would have to
#: anticipate it. The standard is what this library can read back, which
#: `_refuse_unencodable_j2k_frame` states.
#:
#: The `(2, True)` cell **depends on ingest's imagecodecs fallback.**
#: Pillow -- the only JPEG 2000 plugin pydicom has here -- reports
#: `Pillow cannot decode 16-bit multi-sample data correctly`; ingest falls
#: back to `imagecodecs` when pydicom cannot decode (`_decode_pixels`),
#: which reads those frames bit-exactly, `uint16` and `int16`, at the
#: install floor too (imagecodecs 2026.11.11; with pydicom 3.0.2, numpy 2.5.5).
#: **Before narrowing** `_IMAGECODECS_FALLBACK_SYNTAXES` **to exclude JPEG
#: 2000, remove this cell**, or the export writes a file ingest refuses.
#:
#: What the cell costs: a third-party reader with pydicom and only
#: Pillow still cannot decode such a file's `pixel_array`, and the
#: export says so at INFO (`_PILLOW_J2K_NOTE`). A caller exporting for
#: one passes `use_compression=False`. `verify_readback=True` decodes
#: every written file through `_decode_pixels`; `(2, True)` passes it
#: through the imagecodecs fallback, where `pixel_array` with only Pillow
#: raises.
_J2K_ENCODABLE_FRAMES = frozenset({
    (1, False),
    (1, True),
    (2, False),
    (2, True),
})

#: The note for a JPEG 2000 file pydicom's Pillow plugin refuses.
#: It names the reader known to work (pylibjpeg-openjpeg) and not GDCM,
#: which is untested here, and it says "and" rather than "only through",
#: which would claim GDCM by exclusion. No path and no identifier: the
#: parent prefixes the SOP Instance UID.
_PILLOW_J2K_NOTE = (
    "written as JPEG 2000 Lossless at BitsAllocated {bits} with {samples} "
    "samples per pixel, exactly. pydicom's Pillow plugin, the only one of "
    "pydicom's JPEG 2000 plugins this package installs, refuses JPEG 2000 "
    "above 8 bits with "
    "more than one sample (\"Pillow cannot decode 16-bit multi-sample data "
    "correctly\"); pydicom with pylibjpeg-openjpeg reads it exactly, and "
    "this library reads it back through imagecodecs. For a reader with "
    "only Pillow, export with use_compression=False.")

#: The 3-sample labels `_compress_j2k` encodes **with** the multiple
#: component transform, and every one is written `YBR_RCT`
#: (`_j2k_written_label`): `level=0` is the reversible transform, and
#: `YBR_RCT` is its name. `RGB` and `YBR_ICT` are relabelled (`YBR_ICT`
#: since #1080, with an INFO note); `YBR_RCT` keeps its label. Such an
#: instance's samples were already inverse-transformed into memory by the
#: decode that produced them, so applying the transform on re-encode is
#: what makes the label true of the codestream. PS3.5 8.2.4 is symmetric about this: a transformed
#: codestream must carry one of these labels, and an untransformed one
#: must carry components matching its Photometric Interpretation. Every
#: other label -- `YBR_FULL`, `YBR_PARTIAL_420`, `YBR_PARTIAL_422`, and
#: every 1-sample label including `PALETTE COLOR` -- encodes `mct=False`.
#:
#: **That list is this function's, not the worker's.** Through the
#: export worker, a 3-sample `PALETTE COLOR` has already become `RGB`
#: and a 3-sample `YBR_FULL_422` has become `YBR_FULL`, because
#: `_write_pixel_geometry` runs before the encoder; neither reaches this
#: function under its own name. A direct caller can still pass either.
_J2K_MCT_SOURCES = frozenset({"RGB", "YBR_RCT", "YBR_ICT"})


def _j2k_written_label(photometric, samples):
    """The label `_compress_j2k` writes for a declared label and sample count.

    `YBR_RCT` for every 3-sample label it encodes with the transform
    (`_J2K_MCT_SOURCES`); the declared label otherwise. One function, so
    the encoder's relabel and the build half's label judgement
    (`_write_pixel_geometry`, which runs before the encoder) answer about
    the same label: judged as declared, a `YBR_ICT` source would be
    warned about under JPEG 2000 for a label the file does not carry.

    Args:
        photometric (str): The declared label, as `ds` holds it.
        samples (int): SamplesPerPixel.

    Returns:
        str: The label the compressed file carries.
    """
    if samples == 3 and photometric in _J2K_MCT_SOURCES:
        return "YBR_RCT"
    return photometric


#: The INFO note for a `YBR_ICT` label the encoder writes `YBR_RCT`
#: (#1080). A note, not a row: the label is the exporter's spelling of
#: the codestream it writes (the #646 ruling), and no sample changes.
_YBR_ICT_RELABEL_NOTE = (
    "PhotometricInterpretation 'YBR_ICT' was written 'YBR_RCT': the JPEG "
    "2000 codestream this export writes carries the reversible transform, "
    "which YBR_RCT names.")


def _heuristic_lengths(ds, frames, samples) -> Tuple[int, ...]:
    """The encapsulated lengths pydicom mistakes for uncompressed data.

    pydicom 3.0.2 `DecodeRunner._validate_buffer` warns for
    `actual in (expected, expected + expected % 2)`, where `expected` is
    `frame_length(unit="bytes") * number_of_frames` under the file's own
    transfer syntax; this returns those two lengths for a JPEG 2000
    Lossless file.

    Args:
        ds (pydicom.Dataset): The dataset being encoded, for Rows,
            Columns, BitsAllocated and PhotometricInterpretation.
        frames (int): The number of frames.
        samples (int): Samples per pixel.

    Returns:
        Tuple[int, ...]: `(expected, expected + expected % 2)`.
    """
    # pydicom's runner computes the length rather than a formula beside
    # it, so a pydicom that changes the arithmetic changes this too.
    # `DecodeRunner` is imported from its module because `pydicom.pixels`
    # does not re-export it; the `<4.0` cap in `setup.py` keeps the path
    # stable. The import is the module-scope one `_validate_like_pydicom`
    # uses: one site to fix if pydicom moves the class.
    #
    # Two of `frame_length`'s branches cannot be reached from the encoder:
    # BitsAllocated 1 (a bool mask is written at 8, see the `view` above the
    # frame guard) and the native `YBR_FULL_422` correction (the runner is
    # told the syntax is JPEG 2000, and the worker has rewritten that label
    # to `YBR_FULL` before the encoder). The syntax is given, not read:
    # `ds.file_meta` still says Explicit VR LE at this point.
    runner = DecodeRunner(JPEG2000Lossless)
    runner.set_options(rows=int(getattr(ds, "Rows", 0) or 0),
                       columns=int(getattr(ds, "Columns", 0) or 0),
                       samples_per_pixel=int(samples),
                       bits_allocated=int(getattr(ds, "BitsAllocated", 0) or 0),
                       number_of_frames=int(frames),
                       # Read by `frame_length` before it asks whether
                       # the syntax is encapsulated; the value cannot
                       # change the answer under JPEG 2000.
                       photometric_interpretation=str(getattr(
                           ds, "PhotometricInterpretation", "") or ""))
    expected = ceil(runner.frame_length(unit="bytes")
                    * runner.number_of_frames)
    return (expected, expected + expected % 2)


def _j2k_encodable(itemsize, multi_sample) -> bool:
    """Whether a frame of this width and sample count is in `_J2K_ENCODABLE_FRAMES`.

    The one predicate: the export worker asks it to decide whether an
    instance is compressed at all (#771), and `_refuse_unencodable_j2k_frame`
    asks it as the backstop for a direct `_compress_j2k` caller, so the two
    cannot answer differently. Read at call time, never copied.

    Args:
        itemsize (int): The bytes per sample the encoder will see -- 1 for
            a `bool` mask, which it views as `uint8`.
        multi_sample (bool): More than one sample per pixel.

    Returns:
        bool: True when the cell is encodable and reads back exactly.
    """
    return (itemsize, bool(multi_sample)) in _J2K_ENCODABLE_FRAMES


#: The INFO note for a frame the default compression writes uncompressed
#: (#771, owner ruling Q1). No path and no identifier: the parent prefixes
#: the SOP Instance UID. A note and not a row: the file is exact, written in
#: the syntax `use_compression=False` would have written, and a WARNING
#: would grade a correct file REVIEW_REQUIRED.
_J2K_FALLBACK_NOTE = (
    "written uncompressed (Explicit VR Little Endian) under "
    "use_compression=True: JPEG 2000 Lossless here is exact only to 25 "
    "bits, so a {dtype} frame at BitsAllocated {bits} with {samples} "
    "sample(s) per pixel cannot be compressed losslessly. The "
    "samples are written exactly.")

#: The remedy for an inadmissible label on a frame the fallback above
#: wrote uncompressed. A property of the door, as `_PHOTOMETRIC_ICON` is
#: of an icon: the table's ICT/RCT remedy says "export with
#: use_compression=True", which is false for a frame compression cannot
#: carry.
_PHOTOMETRIC_J2K_FALLBACK = (
    "This frame is written uncompressed under use_compression=True as "
    "well, because JPEG 2000 Lossless cannot carry it exactly, so "
    "compressing the export does not change this. Declare the label these "
    "bytes have with set_attr(\"0028,0004\", ...).")


def _refuse_unencodable_j2k_frame(arr, ds, samples):
    """Raise before the encode, naming what the codec will not say.

    Call with the array in its final shape and dtype -- `bool` already
    viewed as `uint8` -- and **before any mutation of** `ds`, so a refused
    instance is left exactly as it was.

    Args:
        arr (np.ndarray): The frame(s) about to be encoded.
        ds (pydicom.Dataset): The dataset, read for BitsAllocated and
            PixelRepresentation in the message.
        samples (int): Samples per pixel.

    Raises:
        _J2kFrameRefusal: The `(itemsize, multi-sample)` cell is not in
            `_J2K_ENCODABLE_FRAMES`.
    """
    if _j2k_encodable(arr.dtype.itemsize, samples > 1):
        return

    # Every 8- and 16-bit cell is encodable, so what reaches here is
    # 32- or 64-bit, and this is the one reason that applies.
    why = (f"the encoder (imagecodecs {imagecodecs.__version__}) is "
           f"exact only to 25 bits, so a 32-bit frame would be written "
           f"wrong and read back wrong, and a 64-bit frame is refused "
           f"by the codec outright")

    raise _J2kFrameRefusal(
        f"Compression failed: JPEG 2000 lossless cannot carry "
        f"{arr.dtype} pixel data at {samples} sample(s) per pixel "
        f"(BitsAllocated "
        f"{getattr(ds, 'BitsAllocated', arr.dtype.itemsize * 8)}, "
        f"PixelRepresentation "
        f"{getattr(ds, 'PixelRepresentation', 1 if arr.dtype.kind == 'i' else 0)})"
        f". Here {why}. Export this study with use_compression=False, "
        f"which writes the same pixels uncompressed and bit-exact.")


def _compress_j2k(ds, pixel_array=None):
    """Compress the dataset's pixels as JPEG 2000 Lossless, in place.

    Each frame is written as a bare JPEG 2000 codestream (transfer syntax
    1.2.840.10008.1.2.4.90), reversible and bit-exact. Accepted: 8-bit and
    16-bit samples at any number of samples per pixel, and `bool`
    (encoded as `uint8`); see `_J2K_ENCODABLE_FRAMES`. 32- and 64-bit
    frames are refused before any encode.

    A 3-sample `RGB`, `YBR_ICT` or `YBR_RCT` source is encoded with the
    multiple-component transform and written `YBR_RCT`, the reversible
    transform's name (`_j2k_written_label`; `YBR_ICT` since #1080);
    every other source is encoded without the transform and keeps its
    label (`_J2K_MCT_SOURCES`).

    Updates `file_meta.TransferSyntaxUID`, `PixelData` and, for an `RGB`
    or `YBR_ICT` source, `PhotometricInterpretation`; mutates nothing
    when it refuses.

    Args:
        ds (pydicom.Dataset): the dataset to compress, in place.
        pixel_array (np.ndarray, optional): the frame(s) to encode. When
            None there is nothing to compress and this returns having done
            nothing.

    Raises:
        _J2kFrameRefusal: The frame's dtype or shape is one this library
            cannot encode and read back exactly; `ds` is unchanged.
        RuntimeError: `Compression failed: ...` for any other failure,
            including a flattened array that does not reshape to the
            dataset's declared geometry.
    """
    try:
        arr = pixel_array
        if arr is None:
            # Nothing to compress: return, leaving `ds` exactly as it was.
            # Do not rebuild the array from `ds.PixelData` here: that is a
            # second decoder that can disagree with the loader (reading
            # the bytes as `uint16` whatever `PixelRepresentation` says
            # compresses signed data to wrong values without raising).
            # Nothing needs it: the export worker, the only caller through
            # `_finalize_dataset`, always passes `pixel_array=arr` and never
            # assigns `ds.PixelData` when compressing. The one path that
            # arrives here with `arr is None` is the float branch, which has
            # deleted (7fe0,0010) and wants the file written uncompressed
            # per PS3.5 8.2.
            return
        else:
            # A flattened (1-D) array is reshaped to the declared geometry.
            if len(arr.shape) == 1:
                frames = getattr(ds, "NumberOfFrames", 1)
                rows = getattr(ds, "Rows", 0)
                cols = getattr(ds, "Columns", 0)
                samples = getattr(ds, "SamplesPerPixel", 1)

                try:
                    target_shape = None
                    if frames > 1:
                        target_shape = (
                            frames, rows, cols, samples) if samples > 1 else (
                            frames, rows, cols)
                    else:
                        target_shape = (rows, cols, samples) if samples > 1 else (rows, cols)

                    if target_shape:
                        arr = arr.reshape(target_shape)
                except Exception as e:
                    # A failed reshape must fail the export: iterating a
                    # 1-D array as frames encodes garbage or crashes with
                    # "tuple index out of range".
                    raise RuntimeError(
                        f"Array shape mismatch. Expected {target_shape} for {
                            arr.size} elements. Error: {e}")

            frames = getattr(ds, "NumberOfFrames", 1)
            samples = getattr(ds, "SamplesPerPixel", 1)

            # Single-sample frames are squeezed to (H, W) or (F, H, W), so
            # each frame reaches the encoder as a 2-D greyscale array.
            if samples == 1:
                if frames == 1:
                    # Expect (H, W) or (1, H, W) or (H, W, 1)
                    if len(arr.shape) == 3:
                        if arr.shape[0] == 1:
                            arr = arr.squeeze(0)  # (1, H, W) -> (H, W)
                        elif arr.shape[-1] == 1:
                            arr = arr.squeeze(-1)  # (H, W, 1) -> (H, W)
                elif frames > 1:
                    # Expect (Frames, H, W) or (Frames, H, W, 1)
                    if len(arr.shape) == 4 and arr.shape[-1] == 1:
                        arr = arr.squeeze(-1)  # (F, H, W, 1) -> (F, H, W)

        frames_data = []

        # A bool frame is stored, declared and exported as 8-bit: the
        # dtype carrier keeps `bool` because no DICOM descriptor can name
        # it, but `set_pixel_data` writes BitsAllocated 8 and
        # PixelRepresentation 0, and the uncompressed path writes
        # `arr.tobytes()` -- one byte per element. `view` rather than
        # `astype` says exactly that: the same bytes, read under the dtype
        # the file declares, with no copy and no conversion to get wrong.
        # The codec refuses kind `b` outright (`ValueError: sample format
        # not supported by codec`), so without this every bool mask would
        # fail the default export.
        if arr.dtype.kind == 'b':
            arr = arr.view(np.uint8)

        # The frame guard runs before any encode and before any mutation
        # of `ds`. It is a positive rule -- encode only what is known to
        # survive a round trip -- because neither the codec's refusals nor
        # its exactness lines up with what is safe to write.
        #
        # 64-bit the codec does refuse, but with a different sentence on
        # different releases (`ValueError: item size not supported by
        # codec`, `Jpeg2kError: opj_encode or opj_write_tile failed`), so
        # a message a user can act on cannot come from the codec.
        #
        # 32-bit it does **not** refuse, and that is the dangerous half:
        # it encodes exactly to 25 bits and wrong above that, and the
        # DICOM file built from a 32-bit codestream raises
        # `RuntimeError: Unable to decode as exceptions were raised by all
        # available plugins` on read. Without this guard the encode
        # succeeds, a file is written, and the audit log says
        # `wrote 1 of 1` beside a file that was **written wrong and would
        # be read back wrong** -- the loss is at the encoder, so a decoder
        # that *does* open the codestream (`imagecodecs.jpeg2k_decode`)
        # hands back the right dtype and shape with silently wrong values
        # rather than raising.
        #
        # 16-bit multi-sample is written: `imagecodecs` encodes it
        # bit-exactly, and although pydicom's only J2K plugin here
        # (Pillow) cannot decode it, ingest falls back to `imagecodecs`, so
        # this library can read its own export; see `_J2K_ENCODABLE_FRAMES`.
        # `int8` RGB is exact too.
        _refuse_unencodable_j2k_frame(arr, ds, samples)

        # The multiple-component transform is the label, and both are
        # decided here. `jpeg2k_encode`'s default turns MCT on for every
        # 3-component frame (the `COD` segment's transform byte is 1 for
        # `uint8`, `uint16` and a YBR_FULL source alike). PS3.5 8.2.4
        # gives that codestream exactly two Photometric Interpretations --
        # `YBR_RCT` for the reversible transform, `YBR_ICT` for the
        # irreversible one -- so MCT under an `RGB` label is
        # non-conformant: a reader that believes the label is told no
        # transform was applied. The readers here recover the samples
        # either way (the codestream carries its own flag), so nothing
        # but conformance shows the mistake. `YBR_RCT` and not `YBR_ICT`:
        # `level=0` is the reversible transform, and it is the only encode
        # this function makes.
        #
        # Three cases, and the rule is symmetric: PS3.5 8.2.4 binds the
        # transform and the label in both directions -- an MCT codestream
        # must say `YBR_RCT`/`YBR_ICT`, and with no transformation applied
        # the components shall correspond to those the Photometric
        # Interpretation specifies. So:
        #
        # 1. An `RGB` source is transformed and **relabelled** `YBR_RCT`.
        #    MCT decorrelates RGB, so it earns its place here (`mct=0` /
        #    `mct=1` size ratios 1.105-2.195 across five sources).
        # 2. A source **already** labelled `YBR_RCT`/`YBR_ICT` is
        #    transformed and written `YBR_RCT`. Such an instance's
        #    samples were inverse-transformed into memory by the decode
        #    that produced them (or given the label by hand), so applying
        #    the transform on re-encode is what makes the label true of
        #    this codestream. Encoding it `mct=False` under the label
        #    would declare a transform over a `COD` transform byte of 0:
        #    the same non-conformance, mirrored. `YBR_ICT` is relabelled
        #    (#1080): it names the irreversible transform, and `level=0`
        #    writes the reversible one. It kept its label until then, a
        #    false name for this codestream. Not relabelled to `RGB`,
        #    which would discard the source's stated colour space.
        # 3. **Every other label** -- `YBR_FULL`, `YBR_PARTIAL_420`,
        #    `YBR_PARTIAL_422`, and every 1-sample label including
        #    `PALETTE COLOR` -- is encoded `mct=False` and keeps its
        #    label. Through the export worker, a 3-sample `PALETTE COLOR`
        #    has already become `RGB` (case 1) and a 3-sample
        #    `YBR_FULL_422` has become `YBR_FULL`, so neither reaches this
        #    function under its own name; a direct caller can still pass
        #    either. `YBR_PARTIAL_*` is a label the export also warns
        #    about: the encoder does not decide admissibility. A
        #    luma/chroma source is already decorrelated, so MCT over it is
        #    both unnameable and larger (on a `YBR_FULL` frame, 66482 bytes
        #    against `mct=False`'s 48819).
        #
        # `mct` is passed in both directions rather than left default, so
        # the flag in the file is this decision and never the codec's.
        #
        # Keyed on the sample count and the declared label, before any
        # encode. The relabel is written after the last frame encodes,
        # beside the transfer syntax, because this function mutates
        # nothing when it refuses.
        photometric = str(getattr(ds, "PhotometricInterpretation", "") or "")
        mct = samples == 3 and photometric in _J2K_MCT_SOURCES

        def encode_frame(frame_arr):
            """One frame to a bare JPEG 2000 lossless codestream.

            Args:
                frame_arr (np.ndarray): One frame, `(rows, cols)` or
                    `(rows, cols, samples)`.

            Returns:
                bytes: The codestream.
            """
            # `codecformat="J2K"` rather than the default: the transfer
            # syntax names a codestream, not a JP2 file. `level=0` is
            # lossless.
            return jpeg2k_encode(frame_arr, level=0, codecformat="J2K",
                                 mct=mct)

        if frames > 1:
            for i in range(frames):
                frames_data.append(encode_frame(arr[i]))
        else:
            frames_data.append(encode_frame(arr))

        # An offset table, unless it makes the length a lie. pydicom's
        # decoder warns "the number of bytes of compressed pixel data
        # matches the expected number for uncompressed data" when an
        # encapsulated value's length falls in its window, and small
        # low-entropy frames land there by chance (about 1 in 5 random
        # 16x16 bool masks), so `verify_readback=True`, and every later
        # reader, would put a false "check the transfer syntax" warning on
        # the caller's stream about a correct file. An empty Basic Offset
        # Table is PS3.5 A.4-legal and shortens the value by 4 bytes per
        # frame; the window is `expected`, or `expected + 1` when that is
        # odd, so the two encapsulations cannot both fall in it. Do not
        # suppress the warning instead: on 3.12 `catch_warnings` mutates
        # the process-global filters, and this runs on threads.
        #
        # The trade, for exactly these files: no table, so the table-based
        # frame check reads nothing (`offset_table_frame_count` answers
        # None) and a reader falls back to one fragment per frame, which is
        # what this encoder writes. The readback still compares every
        # frame's samples.
        encapsulated = encapsulate(frames_data)
        if len(encapsulated) in _heuristic_lengths(ds, frames, samples):
            encapsulated = encapsulate(frames_data, has_bot=False)
        ds.PixelData = encapsulated
        # Group 2 tags belong in `file_meta` only, never on `ds`. The
        # transfer syntax is the encoding: `is_implicit_VR` and
        # `is_little_endian` are not set alongside it, because pydicom
        # derives both from the UID and removes the attributes in 4.0.
        ds.file_meta.TransferSyntaxUID = JPEG2000Lossless
        if mct:
            # The label for the transform the codestream now carries
            # (cases 1 and 2 above): `YBR_RCT`, for an `RGB`, `YBR_ICT` or
            # `YBR_RCT` source alike. Written here, after every frame
            # encoded, so a refusal leaves `ds` saying what it said over
            # the pixels it still has. Re-ingesting this file relabels it
            # `RGB` again, because `jpeg2k_decode` undoes the transform and
            # `DECODER_RELABELS` says so -- the round trip is stable in
            # both directions. The `YBR_ICT` note is the caller's
            # (`_serialize_dicom`), which holds `corrections`.
            ds.PhotometricInterpretation = _j2k_written_label(
                photometric, samples)

    except _J2kFrameRefusal:
        # Re-raised unchanged, ahead of the generic handler below. Wrapped
        # it would read `Compression failed: Compression failed: ...`, and
        # the sentence the user reads must be ours rather than the codec's.
        raise
    except Exception as e:
        raise RuntimeError(f"Compression failed: {e}")


class SidecarPixelLoader:
    """
    Functor for lazy loading of pixel data from sidecar.

    Calling it reads the frame at (`offset`, `length`), checks its sha256
    when a hash is known, and returns it shaped by the descriptors
    captured at construction; any failure raises
    `RuntimeError("Integrity Error: ...")`.

    Picklable, so it crosses into spawned worker processes: it holds a
    snapshot of the instance's descriptors, never the `Instance` itself.
    It must stay a module-level class, or it cannot pickle.

    Args:
        sidecar_path (str): The sidecar file holding the frame.
        offset (int): Byte offset of the frame in the sidecar.
        length (int): Stored length of the frame.
        alg: The frame's compression algorithm, as `SidecarManager`
            names it.
        instance (Instance, optional): Read the descriptors, and the
            hash when `pixel_hash` is not given, from this instance.
        metadata (dict, optional): The descriptors as a mapping
            (`sop_instance_uid`, `rows`, `cols`, `samples`, `frames`,
            `bits`, `pixel_representation`, `pixel_hash`, `pixel_dtype`);
            takes precedence over `instance`.
        pixel_hash (str, optional): Expected sha256 of the stored bytes,
            used with `instance`.

    Raises:
        ValueError: Neither `instance` nor `metadata` was given.
    """

    def __init__(self, sidecar_path, offset, length, alg, instance=None, metadata=None, pixel_hash=None):
        self.sidecar_path = sidecar_path
        self.offset = offset
        self.length = length
        self.alg = alg

        # The descriptors are what the frame is reshaped against:
        # `metadata` when given, else captured from `instance`.
        if metadata:
            self.sop_instance_uid = metadata.get("sop_instance_uid", "Unknown")
            self.rows = metadata.get("rows", 0) or 0
            self.cols = metadata.get("cols", 0) or 0
            self.samples = metadata.get("samples", 1) or 1
            self.frames = metadata.get("frames", 0) or 0
            self.bits = metadata.get("bits", 8) or 8
            self.pixel_representation = metadata.get("pixel_representation", 0) or 0
            self.pixel_hash = metadata.get("pixel_hash", None)
            self.pixel_dtype = metadata.get("pixel_dtype", None)
        elif instance:
            (self.sop_instance_uid, self.rows, self.cols, self.samples,
             self.frames, self.bits, self.pixel_representation,
             self.pixel_dtype) = self._descriptors_from(instance)
            self.pixel_hash = pixel_hash or getattr(instance, "_pixel_hash", None)
        else:
            raise ValueError("SidecarPixelLoader requires either 'instance' or 'metadata'")

    @staticmethod
    def _descriptors_from(instance) -> tuple:
        """Every descriptor `__call__` reads, as the instance holds it now.

        Args:
            instance (Instance): The instance to capture.

        Returns:
            tuple: `(sop_instance_uid, rows, cols, samples, frames, bits,
            pixel_representation, pixel_dtype)`.

        Raises:
            ValueError: A descriptor does not parse as an integer.
            TypeError: A descriptor is not a type `int()` takes.
        """
        # The one place the capture is taken, so `__init__` and
        # `describes` cannot drift apart: a field added to one and not the
        # other would be a descriptor the loader reads and never
        # re-checks. Exactly the fields `__call__` reads, and no others:
        # PhotometricInterpretation, BitsStored, HighBit and
        # PlanarConfiguration change no reading here.
        #
        # The SOP Instance UID is captured only so that after
        # `regenerate_uid` an Integrity Error names the UID the caller now
        # knows the instance by. The cost: after `regenerate_uid()` with no
        # save to rebind the loader, `describes` answers False and every
        # read rebuilds the loader; the pipeline always persists after
        # regenerating a UID, so it never pays it.
        #
        # The float carrier (`PIXEL_DTYPE_ATTR`) is read from the instance
        # rather than derived, because no DICOM descriptor says "float";
        # `set_attr` lowercases its key and so cannot reach it, but a
        # direct write can.
        #
        # One snapshot, then every field from it. Seven separate
        # `attributes.get` calls could straddle a concurrent
        # `attributes.update(...)` and read one layout's Rows with the
        # other's Columns -- a geometry neither layout declared, which on a
        # free-threaded build raises Integrity Errors on reads of a valid
        # frame. `dict()` copies a dict's storage in one step without
        # calling `.get`, so the capture is one layout or the other.
        return ((instance.sop_instance_uid,)
                + SidecarPixelLoader._descriptors_of(dict(instance.attributes)))

    @staticmethod
    def _descriptors_of(attrs) -> tuple:
        """`_descriptors_from` without the UID, from a mapping the caller owns.

        Takes a snapshot, not an instance, so `Instance.set_attr` can ask
        what an edit *would* read as before it writes it, by passing the
        attributes with the edit applied to a copy.

        Args:
            attrs (Mapping): A `DicomItem.attributes`-shaped mapping.

        Returns:
            tuple: `(rows, cols, samples, frames, bits,
            pixel_representation, pixel_dtype)`.

        Raises:
            ValueError: A descriptor does not parse as an integer.
            TypeError: A descriptor is not a type `int()` takes.
        """
        return (int(attrs.get("0028,0010", 0) or 0),
                int(attrs.get("0028,0011", 0) or 0),
                int(attrs.get("0028,0002", 1) or 1),
                int(attrs.get("0028,0008", 0) or 0),
                int(attrs.get("0028,0100", 8) or 8),
                int(attrs.get("0028,0103", 0) or 0),
                attrs.get(PIXEL_DTYPE_ATTR))

    @staticmethod
    def reading_of(attrs) -> tuple:
        """The `(dtype, shape)` a frame stored under `attrs` is read as.

        The loader's reading rule, used by `__call__` and by
        `Instance.set_attr` to tell whether a descriptor edit changes how
        a save and reload would read resident pixels.

        Args:
            attrs (Mapping): A `DicomItem.attributes`-shaped mapping.

        Returns:
            tuple: `(dtype, shape)`, a numpy dtype and the frame's shape.

        Raises:
            ValueError: A descriptor does not parse as an integer.
            TypeError: A descriptor is not a type `int()` takes.
        """
        # The one statement of this rule. A second copy in `entities.py`
        # would be a reading the loader does not make.
        return SidecarPixelLoader._reading(
            SidecarPixelLoader._descriptors_of(attrs))

    @staticmethod
    def _reading(descriptors) -> tuple:
        """`reading_of`, from descriptors already parsed.

        Args:
            descriptors (tuple): `_descriptors_of`'s tuple, in its order.

        Returns:
            tuple: `(dtype, shape)`.
        """
        (rows, cols, samples, frames, bits, pixel_representation,
         pixel_dtype) = descriptors
        # A recorded carrier dtype first: no DICOM descriptor says
        # "float" -- a 32-bit float frame and a 32-bit integer frame both
        # declare BitsAllocated 32 -- and none says "bool" either, since
        # numpy `bool_` and `uint8` both declare BitsAllocated 8 with
        # PixelRepresentation 0. A frame whose dtype is one of those can
        # only be rebuilt from a dtype that was carried, never from one
        # that was inferred. Checked against the allow-list,
        # because this string comes back out of the store and
        # `np.dtype(anything)` is not a thing a loader should do.
        if pixel_dtype in SIDECAR_DTYPE_NAMES:
            dt = np.dtype(pixel_dtype)
        else:
            # BitsAllocated crossed with PixelRepresentation, which
            # between them name every integer dtype the sidecar can hold
            # -- and the legacy bucketing as the fallback, because
            # `BitsAllocated` 1 and 12 are real ingested populations that
            # this table has no row for and must keep decoding as they do.
            # Do not subscript `_INTEGER_DTYPE_BY_BITS` here.
            dt = np.dtype(_integer_dtype(bits, pixel_representation))

        # **Isocenter holds and stores pixels interleaved, always.** The
        # sidecar can hold nothing else: pydicom de-planarises on read,
        # so `ingest_worker` extracts an interleaved `ds.pixel_array`
        # from a planar source too, `set_pixel_data()` is handed an
        # interleaved-shaped array (`resolve_pixel_geometry` reads
        # `(rows, cols, samples)`), and `persist_pixel_data` writes
        # `arr.tobytes()` of that. On pydicom 3.0.2 a 2-frame 3x3 RGB file
        # with PlanarConfiguration 1 and planar bytes 0..53 gives
        # `pixel_array.shape == (2, 3, 3, 3)` and
        # `ravel() == [0 9 18 1 10 19 ...]` -- interleaved.
        #
        # So there is no planar branch here and there must not be one. A
        # (0028,0006) of 1 in `attributes` describes the *source file*,
        # never the frame this reads, and reshaping as
        # `(samples, rows, cols)` plus a transpose would return a
        # transposed image for every colour instance carrying a declared
        # 1. Nor is PlanarConfiguration kept on the loader: a field
        # nothing reads is a second answer waiting to disagree with this
        # one.
        if frames > 1:
            target_shape = (frames, rows, cols, samples)
            if samples == 1:
                target_shape = (frames, rows, cols)
        elif samples > 1:
            target_shape = (rows, cols, samples)
        else:
            target_shape = (rows, cols)
        return dt, target_shape

    def describes(self, instance) -> bool:
        """Whether this loader's capture still matches `instance`.

        The capture is taken once, at construction, and `__call__`
        rebuilds every frame from it rather than from the instance, so a
        descriptor written since leaves it stale. `Instance.get_pixel_data`
        asks this on every read and, on False, reads through
        `for_instance` instead.

        Args:
            instance (Instance): The instance to compare against.

        Returns:
            bool: True when every captured descriptor, and the SOP
            Instance UID, still match.

        Raises:
            ValueError: A descriptor on `instance` does not parse as an
                integer.
            TypeError: A descriptor on `instance` is not a type `int()`
                takes.
        """
        # A stale capture would make the live session read the stored
        # bytes differently from the same store reopened, whether the
        # descriptor was written by `set_attr` or straight to `attributes`.
        return (self.sop_instance_uid, self.rows, self.cols, self.samples,
                self.frames, self.bits, self.pixel_representation,
                self.pixel_dtype) == self._descriptors_from(instance)

    def for_instance(self, instance) -> "SidecarPixelLoader":
        """The same stored bytes, read under `instance`'s descriptors now.

        The new loader keeps this loader's hash, including a None. It is
        not stored on the instance: see the loader arm of
        `Instance.get_pixel_data` for why a read must not write the slot.

        Args:
            instance (Instance): The instance whose current descriptors
                the new loader reads under.

        Returns:
            SidecarPixelLoader: A loader over the same sidecar bytes.

        Raises:
            ValueError: A descriptor on `instance` does not parse as an
                integer.
            TypeError: A descriptor on `instance` is not a type `int()`
                takes.
        """
        fresh = SidecarPixelLoader(self.sidecar_path, self.offset,
                                   self.length, self.alg, instance=instance)
        # The hash is copied, not re-derived: the bytes at this offset did
        # not move, so the integrity question is the one this loader was
        # already answering. Assigned after construction rather than
        # passed as `pixel_hash=`, because the constructor treats a falsy
        # hash as missing and falls back to `instance._pixel_hash`, which
        # can drift from the bytes at this offset.
        fresh.pixel_hash = self.pixel_hash
        return fresh

    def __call__(self):
        mgr = SidecarManager(self.sidecar_path)

        try:
            raw = mgr.read_frame(self.offset, self.length, self.alg)
        except Exception as e:
            raise RuntimeError(
                f"Integrity Error: Failed to read/decompress frame for "
                f"{self.sop_instance_uid}: {describe_exception(e)}")

        if self.pixel_hash:
            curr_hash = hashlib.sha256(raw).hexdigest()
            if curr_hash != self.pixel_hash:
                raise RuntimeError(
                    f"Integrity Error: Pixel data hash mismatch for {self.sop_instance_uid}. "
                    f"Expected {self.pixel_hash}, got {curr_hash}. "
                    f"Loader(offset={self.offset}, length={self.length}, alg={self.alg})"
                )

        # Reconstruct based on the capture, by the one reading rule
        # (`_reading`), in `_frame_from_samples` -- which the file arm of
        # `Instance.get_pixel_data` reads through too.
        return _frame_from_samples(raw, (
            self.rows, self.cols, self.samples, self.frames, self.bits,
            self.pixel_representation, self.pixel_dtype),
            self.sop_instance_uid)


def _frame_from_samples(raw: bytes, descriptors: tuple, uid: str) -> np.ndarray:
    """Stored samples as the frame `descriptors` declare, or an Integrity Error.

    Used for both places samples live: the sidecar
    (`SidecarPixelLoader.__call__`, after its hash check) and a source
    file an `Instance(file_path=...)` names (`Instance.get_pixel_data`).
    One trailing pad sample is tolerated and dropped.

    Args:
        raw (bytes): The stored samples.
        descriptors (tuple): `SidecarPixelLoader._descriptors_of`'s tuple.
        uid (str): The SOP Instance UID the error messages name; no path
            is ever named.

    Returns:
        np.ndarray: The frame, in the shape `_reading` names.

    Raises:
        RuntimeError: `Integrity Error: ...` when the byte count is not
            whole samples, the declared geometry is empty, or the sample
            count differs from the geometry by anything but one trailing
            pad sample.
    """
    # The one reading of samples. Two copies of this would be two answers
    # to "how do these bytes read".
    dt, target_shape = SidecarPixelLoader._reading(descriptors)

    # Before `np.frombuffer`, which raises a bare `ValueError: buffer
    # size must be a multiple of element size` for a byte count that
    # is not whole samples. That is the right refusal in the wrong
    # channel: only `RuntimeError("Integrity Error: ...")` rides the
    # export worker's `Pixel Loader failed` path into an ERROR row,
    # and `entities.get_pixel_data` wraps it as `Pixel Loader failed
    # for <uid>`. A 16-bit frame's byte length is even by
    # construction, so an odd one is not a DICOM pad; it is the wrong
    # bytes.
    itemsize = np.dtype(dt).itemsize
    if len(raw) % itemsize:
        raise RuntimeError(
            f"Integrity Error: frame for {uid} holds "
            f"{len(raw)} bytes, which is not a whole number of "
            f"{itemsize}-byte samples (dtype {np.dtype(dt).name})")

    arr = np.frombuffer(raw, dtype=dt)

    rows, cols, _, frames = descriptors[:4]

    # The element count the bound below compares `arr.size` against.
    target_size = 1
    for d in target_shape:
        target_size *= d

    # A declared geometry of nothing is an integrity failure, not a
    # shape to reshape or pad towards: the integrity hash is over the raw
    # bytes and passes, so without this a caller would get an empty
    # `(0, 0)` image that looks like data. The reachable shape is an
    # instance whose `pixel_array` was assigned directly, so no
    # Rows/Columns were ever written.
    #
    # Kept ahead of the bound rather than folded into it: an *empty*
    # frame satisfies `0 <= 0 <= 1`, and `np.frombuffer(b"")
    # .reshape((0, 0))` succeeds, so the bound alone would return the
    # empty array. `target_size == 0` names exactly
    # that case: `frames` enters the shape only when > 1 and
    # `samples` is normalised to at least 1, so it is zero exactly
    # when Rows or Columns is (Rows=2, Columns=2, Frames=0 loads as
    # `(2, 2)`). Same prefix as the hash mismatch so it rides the
    # export worker's `Pixel Loader failed` channel into an ERROR
    # row. Here, on the path `__call__` takes, and not in a wrapper:
    # the loader pickles into spawned export workers, and a guard
    # installed on the parent would not be in the child.
    if target_size == 0:
        raise RuntimeError(
            f"Integrity Error: {uid} declares no "
            f"pixel geometry (Rows={rows}, Columns={cols}, "
            f"Frames={frames}); a stored frame of {len(raw)} bytes "
            f"cannot be reshaped to nothing")

    # The tolerance is one trailing sample, in elements, and nothing
    # wider in either direction. Why one: DICOM pads an odd-length OB
    # value to even, which for 8-bit data with an odd sample count is
    # exactly one byte, and that is the *only* surplus with a DICOM
    # reason -- ingest itself never writes a pad
    # (`np.ascontiguousarray(ds.pixel_array).tobytes()`). Why elements
    # and not bytes: the byte check above has already refused a partial
    # sample, so here every unit is a whole one.
    #
    # Do not loosen this into "truncate any surplus, return a short
    # frame 1-D": both are the right bytes with the wrong geometry, the
    # hash passes and the reshape is what lies, and no ordering the
    # sidecar gate enforces can catch it. The message names the UID,
    # both sizes and the shape so that an export failing on one frame
    # in ten thousand is diagnosed from that line alone.
    if not target_size <= arr.size <= target_size + 1:
        raise RuntimeError(
            f"Integrity Error: frame for {uid} holds "
            f"{arr.size} samples; geometry {target_shape} needs "
            f"{target_size} (one trailing pad byte is tolerated, "
            f"nothing else)")

    # Cannot fail after the bound: the slice is exactly `target_size`
    # elements, which is the product of `target_shape`.
    return arr[:target_size].reshape(target_shape)


class SidecarWaveformLoader:
    """Functor for lazy loading of waveform samples from the sidecar.

    Calling it returns the decoded samples (`waveform.decode_samples`) of
    the integrity-checked bytes `read_raw` returns.

    Picklable, so it crosses process boundaries: it stores primitive
    geometry rather than an `Instance` reference. It must stay a
    module-level class, or it cannot pickle.

    Args:
        sidecar_path (str): The sidecar file holding the samples.
        offset (int): Byte offset of the frame in the sidecar.
        length (int): Stored length of the frame.
        alg: The frame's compression algorithm, as `SidecarManager`
            names it.
        instance (Instance, optional): Read the geometry from the first
            item of this instance's Waveform Sequence (5400,0100), and the
            hash from it when `waveform_hash` is not given.
        metadata (dict, optional): `num_samples`, `num_channels`,
            `interpretation` and `waveform_hash`; takes precedence over
            `instance`.
        waveform_hash (str, optional): Expected sha256 of the stored
            bytes, used with `instance`.

    Raises:
        ValueError: Neither `instance` nor `metadata` was given, or
            `instance` carries no Waveform Sequence item.
    """

    def __init__(self, sidecar_path, offset, length, alg,
                 instance=None, metadata=None, waveform_hash=None):
        self.sidecar_path = sidecar_path
        self.offset = offset
        self.length = length
        self.alg = alg

        if metadata:
            self.num_samples = metadata.get("num_samples", 0)
            self.num_channels = metadata.get("num_channels", 0)
            self.interpretation = metadata.get("interpretation", "SS")
            self.waveform_hash = metadata.get("waveform_hash")
        elif instance is not None:
            from .waveform import Waveform
            seq = instance.sequences.get("5400,0100")
            if seq is None or not seq.items:
                raise ValueError(
                    "SidecarWaveformLoader requires a Waveform Sequence on the instance")
            wf = Waveform.from_dicom_item(seq.items[0])
            self.num_samples = wf.num_samples
            self.num_channels = wf.num_channels
            self.interpretation = wf.sample_interpretation
            self.waveform_hash = waveform_hash or getattr(instance, "_waveform_hash", None)
        else:
            raise ValueError(
                "SidecarWaveformLoader requires either 'instance' or 'metadata'")

    def read_raw(self) -> bytes:
        """Return the original Waveform Data bytes, integrity-checked.

        What DICOM export writes back, with no decode/re-encode round
        trip. Read through here rather than reading the frame directly to
        get the sha256 verification.

        Returns:
            bytes: The stored Waveform Data bytes.

        Raises:
            ValueError: The bytes do not match the recorded sha256.
        """
        mgr = SidecarManager(self.sidecar_path)
        raw = mgr.read_frame(self.offset, self.length, self.alg)

        if self.waveform_hash:
            actual = hashlib.sha256(raw).hexdigest()
            if actual != self.waveform_hash:
                raise ValueError(
                    f"Waveform integrity check failed: expected "
                    f"{self.waveform_hash}, got {actual}")

        return raw

    def __call__(self):
        from .waveform import decode_samples

        return decode_samples(self.read_raw(), self.interpretation,
                              self.num_samples, self.num_channels)


def format_study_date(study_date) -> str:
    """Render a Study's date as "YYYYMMDD" for use in exported DICOM
    attributes.

    Args:
        study_date (Any): `Study.study_date` -- a `date`/`datetime`-like
            object, a preformatted string, or falsy/None.

    Returns:
        str: "YYYYMMDD" when `study_date` supports `strftime`, else
        `str(study_date)`, else "".
    """
    if not study_date:
        return ""
    if hasattr(study_date, 'strftime'):
        return study_date.strftime("%Y%m%d")
    return str(study_date)


def _get_attr_case_insensitive(attributes: dict, tag: str, default):
    """Look up a DICOM attribute tag tolerating either hex-letter casing.

    Ingested attribute keys are always lowercase, but a graph built
    directly by a caller may spell a tag with uppercase hex letters
    (`"0008,103E"`).

    Args:
        attributes (dict): A `DicomItem.attributes`-shaped dict.
        tag (str): The tag to look up, e.g. `"0008,103e"`.
        default (Any): Returned if `tag` is absent under every casing.

    Returns:
        Any: The attribute value, or `default`.
    """
    # Checking only one casing silently drops values set under the other
    # (the trap `privacy.py`'s `PhiInspector._normalize_tag_keys` removes
    # for PHI-tag config keys). Look a tag up through this rather than
    # re-adding a lower- or upper-casing at the call site.
    if tag in attributes:
        return attributes[tag]
    tag_lower = tag.lower()
    for key, value in attributes.items():
        if isinstance(key, str) and key.lower() == tag_lower:
            return value
    return default


#: `exported_number_text`'s "no such key", told apart from a key that holds
#: None (a zero-length element). A `None` default would read an absent tag
#: as an empty one: `NoNumber` where a removed number must read `0`.
_NO_ATTRIBUTE = object()

#: The range of an IS value (PS3.5 6.2): a number outside it is not one a
#: file can carry, so it names nothing.
_IS_MIN, _IS_MAX = -2**31, 2**31 - 1


def _is_integer_text(text: str) -> bool:
    """Whether `text` is an IS integer spelling in range: `[+-]?digits`."""
    digits = text[1:] if text[:1] in ("+", "-") else text
    # `isascii`: `str.isdigit` also accepts superscripts and other scripts'
    # digits, which `int()` refuses or reads as a different number.
    if not (digits.isascii() and digits.isdigit()):
        return False
    return _IS_MIN <= int(text) <= _IS_MAX


def exported_number_text(attributes, tag) -> str:
    """The text an IS number contributes to a name, read from what the
    export writes: the item's own attribute after the rules (#869).

    The one reader behind the `Series_<n>_...` folder
    (`export_folder_names`) and the WFDB record name
    (`isocenter.exporters.wfdb.record_name_for`), so a name says what the
    file carries. `Series.series_number` and `Instance.instance_number`
    are the source's values as ingested and are not read.

    Args:
        attributes (dict): A `DicomItem.attributes`-shaped dict.
        tag (str): The IS tag, e.g. `"0020,0011"`.

    Returns:
        str: `"0"` when the tag is absent (a rule removed it, or the source
        never had it) or holds anything a name cannot carry as a
        number (multi-valued, decimal, unparseable text, out of the
        IS range, a bool); `""` when it is zero-length, which each
        caller spells its own way; otherwise the value's text,
        stripped, so an IS read as `04` keeps its `0`.
    """
    # The text, not `int(value)`: pydicom's IS keeps its source spelling
    # (`str(IS('04')) == '04'`) and writes it, and the store keeps it
    # across a reopen, so a fresh export and a reopened one name the same
    # folder. The Series' INTEGER column does not keep it, which is why
    # the name no longer reads the Series (the committed fingerprint had
    # `Series_04_` fresh and `Series_4_` reopened).
    value = _get_attr_case_insensitive(attributes, tag, _NO_ATTRIBUTE)
    if value is _NO_ATTRIBUTE:
        return "0"
    if value is None:
        return ""
    if isinstance(value, (list, tuple, MultiValue)):
        return "" if len(value) == 0 else "0"
    # `bool` before `int` (it is one), and `float` before `int` because
    # `ISfloat` is a float and must not name a folder by its decimal.
    if isinstance(value, (bool, float)):
        return "0"
    if isinstance(value, (int, str)):
        text = str(value).strip()
        if isinstance(value, str) and text == "":
            return ""
        return text if _is_integer_text(text) else "0"
    return "0"


def export_folder_names(patient, study, series):
    """Build the Subject/Study/Series folder names for the exported file
    tree: the "Hybrid Naming" scheme `session.export(folder)` writes with
    every format.

    The single source of the output directory layout: every exporter
    and `DicomExporter.write_tree` call this rather than building the
    names themselves, so every export format lands in the same
    `Patient/Study/Series` tree. A subject with no Patient ID is named
    `Subject_UnknownPatient`.

    Args:
        patient (Patient): Patient root.
        study (Study): Study whose folder name is being built.
        series (Series): Series whose folder name is being built.

    Returns:
        tuple[str, str, str]: (subject_folder, study_folder, series_folder)
    """
    # `ConfigLoader.clean_filename` is the one sanitizer for folder names,
    # not a stricter record-name sanitizer such as
    # `isocenter.exporters.wfdb._sanitize` (which forbids spaces): every
    # format's folders must match `_export_dicom`'s character for
    # character.
    #
    # `exported_patient_id`, never `patient_id`: a subject with no Patient
    # ID is keyed on its source Study UID, which must not name a folder.
    # Its folder is `Subject_UnknownPatient`.
    subj_name = "Subject_" + ConfigLoader.clean_filename(
        exported_patient_id(patient) or "UnknownPatient")

    # Study/Series descriptions are read from the FIRST series' FIRST
    # instance -- not from whichever instance a caller happens to be
    # iterating -- matching `_export_dicom`'s "peek" exactly, so every
    # instance in a series lands under the same folder name.
    st_desc = "Study"
    try:
        if study.series and study.series[0].instances:
            st_desc = _get_attr_case_insensitive(
                study.series[0].instances[0].attributes, "0008,1030", "Study")
    except (AttributeError, IndexError, KeyError):
        # No instances, or no description tag: the "Study" default above
        # stands. Narrow on purpose: a broader catch would also swallow
        # Ctrl-C during a long export.
        pass
    st_date = str(study.study_date or "NoDate")
    # The suffix disambiguates two studies sharing a date and description.
    # With no UID there is nothing to disambiguate *with*, so say so:
    # slicing a placeholder (`"Unknown"[-5:]` is "nknow") makes a word
    # from nowhere that looks like real data and sorts among real
    # suffixes. Take the last 5 only when there is a UID to take them
    # from.
    st_uid_suffix = (study.study_instance_uid[-5:]
                     if study.study_instance_uid else "NoUID")
    study_folder = ConfigLoader.clean_filename(f"Study_{st_date}_{st_desc}_{st_uid_suffix}")

    se_desc = "Series"
    try:
        if series.instances:
            se_desc = _get_attr_case_insensitive(
                series.instances[0].attributes, "0008,103e", "Series")
    except (AttributeError, IndexError, KeyError):
        # As above: fall back to the "Series" default.
        pass
    # The number and the modality are what the file carries: the first
    # instance's own `0020,0011` and `0008,0060` after the configuration's
    # rules, read from the same instance as `se_desc` so every instance of
    # a series lands in one folder (#869). Never `Series.series_number` or
    # `Series.modality`: those are the source's values as ingested, and a
    # folder named from them put a number or a modality a rule had removed
    # back into the path. A removed number reads `0`; an empty one reads
    # `NoNumber`, never `str(None)`, which reads as a series *numbered*
    # None rather than one whose number is unknown. A removed or empty
    # modality reads `OT`, the fallback a series with none always had.
    first = series.instances[0].attributes if series.instances else {}
    se_num = exported_number_text(first, "0020,0011") or "NoNumber"
    se_mod = _get_attr_case_insensitive(first, "0008,0060", None)
    se_mod = (se_mod.strip() if isinstance(se_mod, str) else "") or "OT"
    se_uid_suffix = (series.series_instance_uid[-5:]
                     if series.series_instance_uid else "NoUID")
    series_folder = ConfigLoader.clean_filename(
        f"Series_{se_num}_{se_mod}_{se_desc}_{se_uid_suffix}")

    return subj_name, study_folder, series_folder


class FileNameRefused(ValueError):
    """An instance's SOP Instance UID cannot name its exported file.

    Raised by `export_file_name`. Its text names the element and the
    rule, and never the UID or a path: the row that carries it names the
    instance already, and a second copy inside the reason would read as
    the path of a file that was written.
    """


def export_file_name(instance) -> str:
    """The name of an instance's exported file, `<SOP Instance UID>.dcm`,
    or a refusal when that UID cannot name a file.

    The single source of the file name, as `export_folder_names` is of
    the folders: `session.export()`'s plan and `DicomExporter.write_tree`
    both call it (through `export_output_path`), and nothing else formats
    the name.

    **The rule.** A UID is refused when any of these holds, asked in this
    order:

    - It is not a `str` (`bytes`, a list, `None`, a number). The name is
      the UID's text, and the text of a `bytes` is its repr.
    - It is empty: the name would be `.dcm`.
    - `ConfigLoader.clean_filename` would change it. That function strips
      surrounding whitespace, turns a space into `_`, and removes every
      character but word characters, `-` and `.`; so a path separator
      (`/`, ``\\``), a NUL, a newline or any other control character, a
      space, and any of `:*?"<>|` are each refused. A word character is
      Unicode's (``\\w`` under `(?u)`): a letter or digit of any script and
      `_`.
    - It begins with `.`, which covers `.` and `..` and any name a
      directory listing hides.

    Nothing is sanitised: the UID is also what the file carries in
    `(0008,0018)` and what `ExportSummary.written_uids` reports, and a
    name that differed from it would be a second answer to which file is
    which. A conformant UID (digits and dots, PS3.5 section 9.1) is never
    refused and its name is the UID and `.dcm`, byte for byte.

    Two other refusals stand in front of or behind this one, and neither
    is a reason to leave a case out of it. `session.export()`'s leading
    save refuses a UID that is not a `str` (#721), but only for an
    instance it has to write, and `write_tree()` has no save. The write
    refuses an empty Media Storage SOP Instance UID for a hand-built
    instance (#613), but an ingested instance assigned `""` was written
    as `.dcm` (measured on 1.0.0rc15).

    Args:
        instance (Instance): The instance to name.

    Returns:
        str: The file name.

    Raises:
        FileNameRefused: When the UID cannot name a file.
    """
    # Refused, not cleaned, by the owner's ruling (GHSA-2rc2-r9r5-x7hm).
    # Until then both doors joined the UID to the series folder as it
    # stood, while every folder name went through `clean_filename`: a
    # source file whose UID was `../../../../../escaped` was written five
    # directories up, over whatever was there, and reported as written.
    #
    # The suffix is fixed, so `..` alone could only ever name `...dcm`,
    # inside the folder. The leading-dot clause is not there for
    # traversal: it keeps a delivered file from being one a listing does
    # not show.
    #
    # The type is judged before the text, because what is joined to the
    # folder is `f"{uid}.dcm"` and the text of a `bytes` or a list is its
    # repr: `b'../../x'.dcm` holds the separators the text clauses look
    # for, in a value they were never shown. Until #1022 a file that
    # stated `(0008,0018)` as `OB` put `bytes` here; ingest refuses that
    # file now, and a caller's assignment is what is left. `write_tree()`
    # has no save in front of it to refuse that (#721 is
    # `session.export()`'s).
    # `isinstance`, not `type(uid) is str`: ingest holds a UI value as
    # `pydicom.uid.UID`, a `str` subclass.
    uid = instance.sop_instance_uid
    repaired_by_a_pass = ""
    if not isinstance(uid, str):
        # The type's name, never the value.
        reason = f"is held as {type(uid).__name__}, not as text"
    elif uid == "":
        reason = "is empty"
    else:
        if uid != ConfigLoader.clean_filename(uid):
            reason = ("holds a character other than a letter, a digit, "
                      "'_', '-' or '.'")
        elif uid.startswith("."):
            reason = "begins with '.'"
        else:
            return f"{uid}.dcm"
        # Said only where a pass is the ordinary repair. An empty UID is
        # not a source file's (ingest refuses a file without one), and a
        # UID that is not a `str` comes from a file whose `ingest()`
        # raised (#721): neither is a state to send through a pass.
        repaired_by_a_pass = (
            " A pass that replaces (0008,0018), as audit() and anonymize() "
            "do under the default configuration, gives the instance a UID "
            "that can.")
    raise FileNameRefused(
        f"SOP Instance UID (0008,0018) cannot name a file: it {reason}. "
        f"The export names each file by that UID, so no file was written "
        f"for this instance, in the export folder or anywhere else."
        f"{repaired_by_a_pass}")


def export_output_path(directory, instance):
    """Where an instance's file goes in its series folder, or why it has
    nowhere to go.

    What a door that builds an `ExportContext` calls: the path for
    `output_path` and the refusal for `refusal`, in one answer, so a door
    cannot take the name and miss the refusal.

    Args:
        directory (str): The instance's series folder.
        instance (Instance): The instance to place.

    Returns:
        tuple: `(path, None)`, or `("", refusal)` with the
        `FileNameRefused` that `export_file_name` raised.
    """
    # `""`, not the folder and not None: the parent asks
    # `os.path.exists(task.output_path)` of every planned task
    # (`_report_recoverable_identities`, `_report_export_collisions`),
    # and only the empty path answers False without raising.
    try:
        return os.path.join(directory, export_file_name(instance)), None
    except FileNameRefused as refusal:
        return "", refusal


def _is_str(value):
    """The element rule every id selection takes by default."""
    return isinstance(value, str)


def normalize_id_filter(values, option, kind="Patient ID", *,
                        allow_none=True, element=_is_str,
                        element_is="a str", takes=None):
    """The shape of a selection of ids, read once, for every door that
    takes one.

    A shape error is refused with `TypeError` before the door reads,
    flushes or writes anything. An id that is well shaped but names
    nothing here is not refused; `select_patient_ids` counts those.

    - `None` is the only spelling of "every one"; an empty iterable is a
      filter that selects nobody, and comes back as an empty tuple.
      `allow_none=False` refuses `None` (the lock pair, where there is
      no "lock everyone" spelling).
    - An iterator is read once, here, and returned as a tuple.
    - A bare `str` is refused: wrap one id in a list.
      `lock_identities(patient_id)` is the single-id spelling where one
      is meant, and it never reaches this.
    - Bytes-like values and non-iterables are refused.
    - Every element is checked with `element`; the refusal names the
      option, the element's 1-based position and its type.

    No message names a value.

    Args:
        values (Optional[Iterable]): `None`, or any iterable of ids --
            list, tuple, set, frozenset or a one-shot iterator.
        option (str): The argument's name, for the refusal.
        kind (str): What one id is, for the refusal: "Patient ID", or
            "SOP Instance UID" for the store's `instance_uids`.
        allow_none (bool): Whether `None` means every one (True), or is
            refused (the lock pair).
        element (callable): Whether one element is acceptable. The batch
            lock, whose documented input is a list of findings, admits an
            object carrying `patient_id` as well; every other door takes
            the default, a `str`.
        element_is (str): What `element` admits, for the refusal
            ("a str or a finding" on the lock pair).
        takes (str, optional): What the option takes, for the refusals,
            when it is more than this function reads: `export(subset=)`
            also takes a query `str` and a DataFrame, which its caller
            reads before handing the rest here. By default it is
            worked out from `kind` and `allow_none`.

    Returns:
        Optional[tuple]: `None` for every one; otherwise the elements in
        the order given (a `set`'s order is its iteration order),
        possibly empty.

    Raises:
        TypeError: As above, before anything is read or written.
    """
    # Everything refused here is detectable from the argument alone, is
    # always the caller's mistake and has no honest reading. No message
    # names a value: a Patient ID is an identifier, and this text reaches
    # a log file that outlives the session.
    #
    # What the refusals say this option takes: `None` only where it is a
    # reading, so the lock pair's refusals do not offer it.
    if takes is None:
        takes = (f"None or an iterable of {kind}s" if allow_none
                 else f"an iterable of {kind}s")
    # `[]`, `()`, `set()` and `frozenset()` are falsy; a door that read
    # them as "no filter" would write the whole cohort to a caller who
    # asked for none of it. So only `None` is "every one", and the empty
    # tuple returned below is deliberately not `None`. For the lock pair,
    # `None` read as every patient would lock the whole session.
    if values is None:
        if allow_none:
            return None
        raise TypeError(
            f"{option} takes {takes}, not None: there is no "
            f"spelling for every patient here. The report `audit()` "
            f"returns selects every patient its scan found.")
    # A `str` is an iterable of characters, which a door could read as one
    # id, as a substring match or as characters: no one reading.
    if isinstance(values, str):
        raise TypeError(
            f"{option} takes {takes}, not a bare str: "
            f"a str is itself an iterable of characters, so it has no one "
            f"reading as a selection. Wrap one {kind} in a list: "
            f"{option}=[...].")
    # No id in the graph is `bytes`, and a `memoryview` would select
    # nobody in silence because it has no `__contains__`.
    if isinstance(values, (bytes, bytearray, memoryview)):
        raise TypeError(
            f"{option} was given a bytes-like value "
            f"({type(values).__name__}); every {kind} in the graph is a "
            f"str, so nothing could ever match it and the call would "
            f"select nothing and call it a success. Pass an iterable of "
            f"str.")
    # `iter()` alone inside the `try`: a `TypeError` raised while an
    # iterator runs is the iterator's own, not a shape we refuse.
    try:
        iterator = iter(values)
    except TypeError as exc:
        raise TypeError(
            f"{option} takes {takes}; got "
            f"{type(values).__name__}.") from exc
    # Materialised once, here: a generator handed to a walk is exhausted
    # by the first membership test, and one handed to `IN (?, ...)`
    # placeholders is consumed building them.
    materialised = tuple(iterator)
    # Every element, because `[b"PAT-A"]`, `[42]` and `[None]` would each
    # select nobody in silence.
    for position, value in enumerate(materialised, start=1):
        if not element(value):
            raise TypeError(
                f"{option} holds a {type(value).__name__} at position "
                f"{position}, which is not {element_is}: every {kind} is "
                f"a str, so it could never match, and it would select "
                f"nothing in silence.")
    return materialised


class PatientSelection(NamedTuple):
    """What a `patient_ids` argument selected, from `select_patient_ids`."""

    #: The Patient IDs to select, or `None` for every patient.
    ids: Optional[FrozenSet[str]]
    #: How many ids were given, counting each position.
    given: int
    #: The 1-based positions whose id no patient holds, in the order given.
    unmatched: Tuple[int, ...]


def select_patient_ids(patient_ids, patients, option="patient_ids"):
    """The one reading of `patient_ids`, for every door that selects
    patients.

    `DicomSession._export_dicom`, `exporters.wfdb.WfdbExporter.export` and
    `DicomSession.get_cohort_report` (and `export_dataframe` through it)
    call this, so one argument selects one cohort whichever door it goes
    through.

    First `normalize_id_filter` (which refuses a wrongly shaped argument),
    then the positions whose id no patient in `patients` holds. Pure: it
    logs nothing and writes nothing, so each door decides when a count is
    owed.

    Selection is by `Patient.patient_id`, exactly: after `anonymize()` a
    patient is selected by its replacement ID, and a subject whose files
    carried no Patient ID by the key the graph holds for it (the
    `PatientID` column of `get_cohort_report`), not by `""`.

    Args:
        patient_ids (Optional[Iterable[str]]): The selection, as
            `normalize_id_filter` reads it; `None` selects every patient.
        patients (Iterable[Patient]): The patients to match against.
        option (str): The argument's name, for a refusal.

    Returns:
        PatientSelection: `ids` is `None` for every patient, else a
        frozenset; `unmatched` counts a duplicated unknown id at each
        position it appears.

    Raises:
        TypeError: `patient_ids` is wrongly shaped (`normalize_id_filter`).
    """
    # A new door that selects patients must call this too, or a cohort
    # report and an export of "the same" `patient_ids` can name different
    # patients. `lock_identities_batch` and
    # `SqliteStore.get_flattened_instances` read the shape through
    # `normalize_id_filter` directly: the batch because its input may be
    # findings, the store because it has no graph to count against.
    # Pure so that a refused export never says it selected short:
    # `_export_dicom` reports the count only once the export is certain
    # to run.
    values = normalize_id_filter(patient_ids, option)
    if values is None:
        return PatientSelection(None, 0, ())
    held = {patient.patient_id for patient in patients}
    unmatched = tuple(position
                      for position, value in enumerate(values, start=1)
                      if value not in held)
    return PatientSelection(frozenset(values), len(values), unmatched)


#: How many unmatched positions the sentence lists before "and N more".
_UNMATCHED_POSITIONS_LISTED = 10


def _unmatched_count(selection, noun):
    """"N of the M <noun>s given (positions ..., in the order given); it
    selects nothing" -- the arithmetic both unmatched sentences share, so
    the cap and the plurals cannot drift between `patient_ids` and
    `subset`."""
    count, given = len(selection.unmatched), selection.given
    shown = selection.unmatched[:_UNMATCHED_POSITIONS_LISTED]
    positions = ", ".join(str(position) for position in shown)
    if count > len(shown):
        positions += f", and {count - len(shown)} more"
    return (f"{count} of the {given} {noun}{'' if given == 1 else 's'} "
            f"given (position{'' if count == 1 else 's'} {positions}, in "
            f"the order given); {'it selects' if count == 1 else 'they select'} "
            f"nothing")


def unmatched_patient_ids_sentence(selection, option="patient_ids"):
    """The one spelling of the unmatched-id count, for the log line and the
    audit row. Numbers and positions only, never an id.

    Its pinned substring is "no patient in the session matches", chosen so
    the singular and the plural read the same way.

    Args:
        selection (PatientSelection): `select_patient_ids`'s answer.
        option (str): The argument's name, which the sentence opens with.

    Returns:
        str: The sentence.
    """
    return (f"{option}: no patient in the session matches "
            f"{_unmatched_count(selection, 'id')}. After anonymize(), a "
            f"patient is selected by its replacement Patient ID.")


def unmatched_subset_uids_sentence(selection):
    """The unmatched-UID count of `export(subset=)`, for the log line and
    the audit row. Numbers and positions only, never a UID.

    Its pinned substring is "nothing in the session matches". No level
    is named: each element is matched at all four levels. The sentence
    ends with the UID replacement rule: a Study, Series or SOP Instance
    UID taken before `anonymize()` or `redact()` still names its entity
    (`Session._subset_names`), and a Patient ID -- a keyed pseudonym,
    not a UID replacement -- does not.

    Args:
        selection (_SubsetSelection): The subset's selection
            (`Session._resolve_subset`), with the `given` and `unmatched`
            fields `PatientSelection` has.

    Returns:
        str: The sentence.
    """
    return (f"subset: nothing in the session matches "
            f"{_unmatched_count(selection, 'UID')}. A Study, Series or SOP "
            f"Instance UID taken before anonymize() or redact() still names "
            f"its entity; a Patient ID does not: select by the replacement "
            f"Patient ID.")


def export_stamp_attributes(patient, study, series):
    """The patient, study and series tags stamped onto every exported
    instance, for both write doors.

    What the export writes over the instance's own attributes, as
    `export_folder_names` is where it writes them; `session.export()` and
    `DicomExporter.write_tree()` both use it. Equipment (Manufacturer,
    Model Name, Device Serial Number), Series Number, Modality and Study
    Time are never stamped: they are written from the instance, which is
    what `anonymize()` edits (#570, #869, #953). A hand-built graph gets
    equipment, Series Number and Modality onto the instances from
    `SeriesBuilder`, and sets `(0008,0030)` on its instances when it
    wants a Study Time; `Study.study_time` reaches no file.

    Args:
        patient (Patient): The patient root.
        study (Study): The study the instance belongs to.
        series (Series): The series the instance belongs to.

    Returns:
        Tuple[dict, dict, dict]: `(patient_attributes, study_attributes,
        series_attributes)`, keyed by `"gggg,eeee"`.
    """
    # Three things this deliberately does not stamp; do not add any:
    #
    # * No Study Time, from `Study.study_time` or as a literal (#953).
    #   Each file carries its own instance's `0008,0030`, the element
    #   `anonymize()` applies a configuration's rule to. Stamped from the
    #   Study, a time a caller had set was written over an element the
    #   policy had emptied, removed or replaced, under a PASS and
    #   `(0012,0062) YES`; and since `study_time` is not stored, a
    #   reopened export of the same store wrote something else. The
    #   worker writes a zero-length Study Time when the instance has none
    #   (Type 2 "unknown"); a literal is a fabricated clinical time.
    # * No equipment. It comes from the instance, which is what
    #   `anonymize()` edits; `Series.equipment` keeps the source serial on
    #   purpose, because `redact()` matches rules on it, so stamping from
    #   it would put the scanner's real serial back into a de-identified
    #   file.
    # * No Series Number and no Modality; see `series_attributes` below.
    patient_attributes = {
        "0010,0010": patient.patient_name,
        # Empty for a subject with no Patient ID, under KEEP and REPLACE
        # alike: what its source had, and never
        # the synthetic key or the placeholder `UnknownPatient`.
        "0010,0020": exported_patient_id(patient),
    }
    # No `getattr` arms for fields no entity has (`birth_date`, `sex`,
    # `accession_number`, `series_description`; removed in #869): they
    # never fired, and a stamp the inventory test cannot see is how #869
    # hid. A field added later is stamped here by name, where
    # `test_every_stamped_tag_has_an_owner_arm_or_a_reason` reads it.

    study_attributes = {
        "0020,000d": study.study_instance_uid,
        # Formatted, so one string reaches `_merge` whether the entity
        # holds a `date`, a string or None.
        "0008,0020": format_study_date(study.study_date),
    }

    # No Series Number and no Modality (#869): each file carries its own
    # instance's `0020,0011` and `0008,0060`, the elements `anonymize()`
    # applies a configuration's rules to, as for equipment above.
    # `Series.series_number` and `Series.modality` are the source's values
    # as ingested; stamped over the instance's, they put back a number or
    # a modality a rule had removed or replaced, under a PASS and
    # `(0012,0062) YES`. A tag stamped here must be one `anonymize()` keeps
    # in step with its owner (`RemediationService._owner_stamps_copy`);
    # `test_every_stamped_tag_has_an_owner_arm_or_a_reason` pins that.
    series_attributes = {
        "0020,000e": series.series_instance_uid,
    }
    return patient_attributes, study_attributes, series_attributes


#: (7FE0,0010) Pixel Data, the one ambiguous VR this pass must not answer:
#: see `_resolve_ambiguous_vrs`.
_PIXEL_DATA_TAG = 0x7FE00010

#: (5400,0110) Channel Minimum Value, (5400,0112) Channel Maximum Value,
#: (5400,100A) Waveform Padding Value, (5400,1010) Waveform Data -- the four
#: whose `OB or OW` pydicom resolves from Waveform Bits Allocated, read from
#: the *nearest* dataset only. Spelled here rather than imported from
#: `pydicom.filewriter._AMBIGUOUS_OB_OW_TAGS` because what this module needs
#: is not pydicom's table but the set whose width lives one level up.
_AMBIGUOUS_WAVEFORM_TAGS = frozenset({0x54000110, 0x54000112,
                                      0x5400100A, 0x54001010})

#: (0028,3006) LUT Data, whose `US or OW` pydicom resolves from the first
#: value of the LUT Descriptor beside it -- the other Type 1 omission a
#: source can make that this pass has to choose an arm for.
_LUT_DATA_TAG = 0x00283006

#: (0028,3002) LUT Descriptor, the sibling that decides it.
_LUT_DESCRIPTOR_TAG = 0x00283002


def _lut_descriptor_values(ds) -> int:
    """How many values the LUT Descriptor in `ds` holds (#703).

    Read with `get_item(..., keep_deferred=True)`, the one spelling that
    converts nothing: on the read side the element may still be raw, and
    `ds[tag]` would resolve the descriptor's own `US or SS`, which can
    raise. A bare `get_item(tag)` is not that spelling: it converts a raw
    element through `ds[tag]` and leaves the converted one in the dataset
    (review of #947).
    """
    value = ds.get_item(_LUT_DESCRIPTOR_TAG, keep_deferred=True).value
    if value is None:
        return 0
    if isinstance(value, (bytes, bytearray)):
        return len(value) // 2
    if isinstance(value, (list, tuple, MultiValue)):
        return len(value)
    return 1


#: How many elements `_ambiguous_vr_warning` names before counting the rest,
#: for the same reason `_RE_VR_NAMED` exists: a 12-channel ECG whose waveform
#: item never declared its bit depth has 25 of them.
_AMBIGUOUS_NAMED = 10


def _fitting_arm(arms, values):
    """`US` or `SS`, whichever is in `arms` and holds every value.

    `US` when both hold every value; None when neither does.
    """
    # `US` first: both arms write identical bytes for a value both hold,
    # so the choice only shows in an explicit-VR file's VR field, and the
    # rule there is unsigned-first.
    if "US" in arms and all(0 <= x <= 0xFFFF for x in values):
        return "US"
    if "SS" in arms and all(-0x8000 <= x <= 0x7FFF for x in values):
        return "SS"
    return None


def _int_values(value):
    """`value` as a list of ints, or None if it is not all integers."""
    if isinstance(value, (bytes, bytearray, memoryview)) or value is None:
        return None
    values = list(value) if isinstance(value, (list, tuple, MultiValue)) \
        else [value]
    if not values or not all(isinstance(x, numbers.Integral) for x in values):
        return None
    return [int(x) for x in values]


def _pixel_representation(ancestors):
    """Pixel Representation for the `US or SS` family, or None if none.

    The nearest ancestor that carries one, else the `_pixel_rep` a read
    propagated into sequence items, as pydicom's `US or SS` arm reads it.
    None means the chain declares none; callers read that as unsigned,
    but must not report it as a declared Pixel Representation.
    """
    # Spelled out rather than calling
    # `pydicom.filewriter._correct_ambiguous_vr_element`'s arm: that arm
    # is reached only for the twenty tags pydicom tabulates, and the same
    # rule is the right answer for the five it leaves out (all retired);
    # and its last branch reads `ds.PixelRepresentation == 0` after
    # establishing the element is absent, which raises `AttributeError`
    # for a dataset with pixels and no Pixel Representation instead of
    # returning the 1 it means. None, not 0, is kept apart from a declared
    # 0 because a `WARNING` row saying "Pixel Representation names US"
    # about a file carrying no such element would be a false statement
    # about the caller's data.
    for anc in ancestors:
        rep = getattr(anc, "PixelRepresentation", None)
        if rep is not None:
            return int(rep)
    for anc in ancestors:
        rep = getattr(anc, "_pixel_rep", None)
        if rep is not None:
            return int(rep)
    # Nothing in the chain declares one. pydicom's arm splits here -- 0 for
    # a dataset with neither the element nor pixels, 1 otherwise -- and
    # callers take unsigned for both halves. A source whose *top-level*
    # Pixel Data has no Pixel Representation is refused at ingest on both
    # routes, while decompressing. A sequence item with Pixel Data and none
    # -- an icon -- is not refused: its pixels are dropped with a
    # `DATA_LOSS` row, and its `US or SS` elements are read unsigned (by
    # this rule, through `_read_element`, under Implicit VR or as `UN`).
    # So the items that reach this with pixels are items whose pixels are
    # not written. Unsigned is also the write path's best effort: the
    # bytes are the source's either way, and the arm is the one more
    # readers will read correctly (a signed source loses its sign in the
    # VR field). None rather than 0 because only the caller that *reports*
    # the choice needs to know the difference, and it must not report a
    # header the file lacks.
    return None


def _waveform_bits(ancestors):
    """Waveform Bits Allocated from the nearest ancestor that declares it."""
    for anc in ancestors:
        bits = getattr(anc, "WaveformBitsAllocated", None)
        if bits is not None:
            return int(bits)
    return None


def _ambiguous_arm_loss(ds, elem, losses, tag, arms):
    """Drop an element no arm of its ambiguous VR can hold, with one row.

    Deletes `elem` from `ds` and appends one `(scope, detail)` loss to
    `losses`.
    """
    # Both halves of one rule end here -- the arm this pass chose for a
    # tag pydicom's tables omit, and the arm pydicom chose and the value
    # vetoed -- so a caller reads one sentence, written in one place. The
    # element goes rather than staying: kept, it would hand `save_as` a VR
    # no writer can serve, failing the whole file.
    del ds[elem.tag]
    losses.append((
        loss_scope_for_tag(tag),
        f"Tag ({tag}) not exported (data loss): its value fits no numeric "
        f"arm of {' or '.join(arms)}."))


def _ambiguous_veto_clause(tag, written, named):
    """The one spelling of the contradiction clause.

    `named` is the arm the header's Pixel Representation names, or None
    where no Pixel Representation is declared anywhere in the chain; the
    clause then says so instead of naming an element the file does not
    carry.
    """
    # Two sites reach this: the arm pydicom named and the arm this pass
    # named for a tag pydicom's tables omit. The same fact is being stated,
    # so the sentence must not depend on which of them chose it, and an
    # edit to the wording must not be able to leave one site stale.
    #
    # With `named` None the arm is this library's default (unsigned,
    # pydicom's own answer for a dataset with neither the element nor
    # pixels), not a claim the source made, and a `WARNING` row is read as
    # a fact about the caller's data. That case leads with the omission,
    # like the other omission clauses; the contradiction case leads with
    # the arm, because there the arm is the fact (`_ambiguous_vr_warning`).
    if named is None:
        return (f"({tag}): no Pixel Representation is declared anywhere "
                f"above it, and the unsigned arm it defaults to cannot "
                f"hold the value, so {written} was written")
    return (f"({tag}) written {written}, Pixel Representation names "
            f"{named} and the value needs {written}")


def _ambiguous_vr_warning(clauses) -> Optional[str]:
    """The one `WARNING` sentence for an instance's unresolvable ambiguous
    VRs, or None when there are none.

    One sentence per instance, not per element, naming at most
    `_AMBIGUOUS_NAMED` clauses and counting the rest. The clauses name
    only the choices a reader could see differently: where the standard
    names an attribute that decides the VR and the source does not carry
    it, or carries one the value contradicts.
    """
    # A tag the standard gives no decider at all -- DICONDE, Curve Data,
    # Audio Sample Data, Variable Pixel Data, the retired descriptors --
    # is not a shortcoming of the source's file and takes no clause: the
    # bytes written are theirs and nothing about their data is wrong.
    #
    # The omission clauses (no Waveform Bits Allocated, no LUT Descriptor,
    # no Pixel Representation at all) lead with what the source does not
    # carry, because that is the fact about the caller's data; the one
    # contradiction clause leads with the arm, because there the arm *is*
    # the fact. The last omission and the contradiction are the same
    # value-versus-arm situation told from opposite ends.
    #
    # The waveform clause fires below the top level only, which is
    # pydicom's line: a top-level (5400,0110), (5400,0112) or (5400,100A)
    # with no Waveform Bits Allocated anywhere is answered `OW` by pydicom
    # from the root dataset's `original_encoding`, so nothing was chosen
    # here and a clause would claim otherwise. Inside a Waveform Sequence
    # item there is no encoding to fall back on.
    if not clauses:
        return None
    named = "; ".join(clauses[:_AMBIGUOUS_NAMED])
    rest = len(clauses) - min(len(clauses), _AMBIGUOUS_NAMED)
    return (f"Ambiguous value representation{'s' if len(clauses) > 1 else ''} "
            f"{named}" + (f"; and {rest} more" if rest else "") + ". The "
            f"written bytes are the source's; what this library had to "
            f"choose is the value representation the file declares, which "
            f"decides how a reader interprets those bytes.")


def _resolve_ambiguous_vrs(ds, losses, warnings, ancestors=None, rows=None):
    """Give every ambiguous VR in `ds` a concrete arm, before `save_as`.

    Recurses into sequence items. Each element goes to pydicom's
    `correct_ambiguous_vr_element` first; this pass decides only where
    pydicom raised, left the VR ambiguous, or named an arm the value does
    not fit. Call it on the complete dataset, just before the write.

    It never raises. An element this pass cannot place is deleted from
    `ds` with one `DATA_LOSS` entry on `losses`. Postcondition: no element
    but Pixel Data, which pydicom resolves at the write, leaves with a VR
    in `AMBIGUOUS_VR`.

    Args:
        ds (pydicom.Dataset): The dataset about to be written; edited in
            place.
        losses (list): Appended to with `(scope, detail)` per dropped
            element.
        warnings (list): Appended to with `_ambiguous_vr_warning`'s one
            sentence for the instance, at the top-level call only.
        ancestors (list, optional): `ds` and the datasets above it,
            nearest first; None at the top level.
        rows (list, optional): The clauses collected so far, shared
            across the recursion; None at the top level.
    """
    # Anything but pydicom first would be a second ambiguity table
    # drifting from pydicom's -- the trap `_numeric_arm` names.
    #
    # Here, and not in `_merge`, because the deciding sibling is a
    # *sibling*: LUT Descriptor, Waveform Bits Allocated and Pixel
    # Representation may be merged after the element that needs them, and
    # a nested element's decider lives one or more levels up, in an item
    # `_merge` has not been handed. The dataset is only complete at the
    # write, which is also where pydicom itself asks the question.
    #
    # Never raising is the point: pydicom's own resolution failure is an
    # `AttributeError` from inside `dcmwrite`, past every per-element
    # `try`, so it would cost the whole file.
    ancestors = [ds] if ancestors is None else ancestors
    rows = [] if rows is None else rows
    for tag in list(ds.keys()):
        # `ds[tag]`, not `get_item`, and the difference matters: for a
        # `RawDataElement` `Dataset.__getitem__` resolves the ambiguous VR
        # itself, with no ancestors, and re-raises pydicom's
        # `AttributeError` from here -- outside the per-element `try`
        # below, so it would fail the whole file, or give a second answer
        # to the question this pass exists to answer. It is safe only
        # because every element in this dataset was put there by
        # `_merge`/`add_new` and none of them is raw.
        elem = ds[tag]
        if elem.VR == "SQ":
            for item in elem.value:
                _resolve_ambiguous_vrs(item, losses, warnings,
                                       [item] + ancestors, rows)
            continue
        if str(elem.VR) not in AMBIGUOUS_VR:
            continue
        if int(tag) == _PIXEL_DATA_TAG:
            # The one ambiguous VR whose answer depends on something the
            # write path establishes *after* this pass. PS3.5 A.4's `OB`
            # follows from the undefined length `save_as` gives an
            # encapsulated stream, and here the element still carries a
            # defined length and an `original_encoding` of (True, True),
            # which sends pydicom down its Implicit VR arm and answers
            # `OW`. That is the answer pydicom gives an uncompressed file
            # at the write too (`OW` at 8 bits as at 16, which PS3.5 A.2
            # allows, #1107), but asking it early turns every compressed
            # export's `OB` into `OW`. pydicom asks it again at the
            # write, where the flag is true, so leaving it alone is both
            # correct and complete. Pixel Data is the only arm in pydicom
            # 3.0.2 that reads write-time state; re-read
            # `_correct_ambiguous_vr_element` on every pydicom bump.
            continue
        try:
            _resolve_one_ambiguous_vr(elem, ds, ancestors, losses, rows)
        except Exception as exc:  # noqa: BLE001 -- see "Never raising" above
            del ds[tag]
            losses.append((
                loss_scope_for_tag(f"{tag.group:04x},{tag.element:04x}"),
                f"Tag ({tag.group:04x},{tag.element:04x}) not exported (data "
                f"loss): its value representation is {elem.VR}, and no arm "
                f"of it could be given to the value "
                f"({describe_exception(exc)})."))
    if ancestors[1:]:
        return
    warning = _ambiguous_vr_warning(rows)
    if warning is not None:
        warnings.append(warning)


def _resolve_one_ambiguous_vr(elem, ds, ancestors, losses, rows,
                              little_endian=True):
    """One element of `_resolve_ambiguous_vrs`. Appends to `rows` the
    choices a reader could see differently; see `_ambiguous_vr_warning`.

    `little_endian` is the byte order of a byte value handed in: the
    export pass leaves the default, and `_read_element` passes the
    source's."""
    # A big-endian source's `US or SS` bytes converted as little-endian
    # would read 3 as 768, which is why the read side passes its order.
    arms = str(elem.VR).split(" or ")
    tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
    unresolved = False
    try:
        correct_ambiguous_vr_element(elem, ds, little_endian, ancestors)
    except AttributeError:
        # pydicom's wrapped raise: the sibling its rule reads is absent
        # from the nearest dataset. Not `elem.VR`'s fault and not fatal.
        unresolved = True
    except TypeError:
        # #703 and #972 (ruled 2026-10-07: narrow in v1.1). Two arms of
        # pydicom 3.0.2's resolver raise `TypeError` when the sibling
        # they decide from is there and holds a value they cannot use:
        # LUT Data's subscript of a LUT Descriptor holding no value (None)
        # or one (an int), and the `OB or OW` waveform arm's
        # `WaveformBitsAllocated > 8` against a zero-length (None) or
        # text sibling. Both are "the decider cannot decide", so both are
        # unresolved and take the arms below, as they did before #972.
        # Its wrapper does not re-raise it, so until #703 it reached
        # `_resolve_ambiguous_vrs`' `except Exception` and the element
        # was dropped with a row in pydicom's words.
        #
        # The other arm that can raise it is `US or SS`, which converts
        # the value: there the `TypeError` is a value pydicom could not
        # convert (a `timedelta64` was the one measured), and taking it
        # for unresolved wrote that value under a VR it had never been
        # asked about. So it is re-raised, and that same
        # `except Exception` makes it this element's row. Keyed on the
        # tag, never on pydicom's message. A zero-length Waveform Bits
        # Allocated reaches the waveform arm from a source file (X5
        # review), which is why it is not narrowed to LUT Data alone.
        # Re-read `_correct_ambiguous_vr_element` on every pydicom bump.
        if (elem.tag != _LUT_DATA_TAG
                and elem.tag not in _AMBIGUOUS_WAVEFORM_TAGS):
            raise
        unresolved = True
    if not unresolved and str(elem.VR) not in AMBIGUOUS_VR:
        # pydicom answered, so what it answered is what the header names
        # -- except where the chain declares no Pixel Representation at
        # all, and its `US or SS` arm defaults to `US` for a dataset with
        # no pixels either. `None` then, so the row cannot name an element
        # the file does not carry.
        _veto_ambiguous_arm(elem, ds, arms, losses, rows,
                            _named_arm(ancestors, elem.VR))
        return

    value = elem.value
    if value is None or isinstance(value, (bytes, bytearray, memoryview)):
        if "OW" in arms:
            # Every ambiguous VR string that can hold bytes has an `OW`
            # arm: `OB or OW`, `US or OW`, `US or SS or OW`. `US or SS`
            # has none, and is the branch below.
            bits = (_waveform_bits(ancestors)
                    if elem.tag in _AMBIGUOUS_WAVEFORM_TAGS else None)
            if bits is not None:
                # PS3.5 8.3: `OB` at 8 bits or fewer, `OW` above.
                elem.VR = "OW" if bits > 8 else "OB"
            else:
                # `OW`. The two writers write the same bytes and pad an
                # odd length the same way, so for a byte stream this
                # shows only in an explicit-VR file's VR field -- and a
                # value read from a file is never odd, because every
                # element length in a DICOM file is even.
                elem.VR = "OW"
                if elem.tag in _AMBIGUOUS_WAVEFORM_TAGS:
                    rows.append(
                        f"({tag}): no Waveform Bits Allocated is declared "
                        f"anywhere above it, and PS3.5 8.3 decides between "
                        f"OB and OW by the bit depth, so {elem.VR} was "
                        f"written")
                elif elem.tag == _LUT_DATA_TAG and _LUT_DESCRIPTOR_TAG in ds:
                    # #703. "Declares no LUT Descriptor" would be false
                    # of this file: it has one, and pydicom could not
                    # read a first value off it. Only 0 and 1 reach
                    # here; two values or more are a `MultiValue`, whose
                    # `[0]` pydicom reads, and the element resolves.
                    held = _lut_descriptor_values(ds)
                    rows.append(
                        f"({tag}): the LUT Descriptor beside it holds "
                        f"{held} value(s), not the three whose first "
                        f"decides between US and OW, so {elem.VR} was "
                        f"written")
                elif elem.tag == _LUT_DATA_TAG:
                    rows.append(
                        f"({tag}): the LUT it belongs to declares no LUT "
                        f"Descriptor, whose first value decides between US "
                        f"and OW, so {elem.VR} was written")
        else:
            # `US or SS` over bytes: pydicom's Pixel Representation rule,
            # extended to the tags its table leaves out.
            # `or 0`: a chain that declares nothing takes the unsigned
            # arm, exactly as a declared 0 does. Only the row needs the
            # two cases apart, and `_named_arm` is what keeps them apart.
            rep = _pixel_representation(ancestors) or 0
            elem.VR = "US" if rep == 0 else "SS"
            elem.value = convert_numbers(bytes(value or b""), little_endian,
                                         "H" if rep == 0 else "h")
            _veto_ambiguous_arm(elem, ds, arms, losses, rows,
                                _named_arm(ancestors, elem.VR))
        return

    values = _int_values(value)
    if values is not None and "OW" not in arms:
        # `US or SS` over numbers: the same decider as the bytes branch
        # above, so one tag does not get two answers depending on which
        # syntax its source was written in -- an Implicit VR source hands
        # these back as bytes and an Explicit VR one as numbers, and both
        # mean the same element. Pixel Representation is what pydicom
        # applies to the twenty tags it tabulates; the value only speaks
        # where the header's answer cannot hold it.
        rep = _pixel_representation(ancestors) or 0
        preferred = "US" if rep == 0 else "SS"
        if _fitting_arm([preferred], values) is not None:
            elem.VR = preferred
            return
        other = _fitting_arm(arms, values)
        if other is not None:
            elem.VR = other
            rows.append(_ambiguous_veto_clause(
                tag, other, _named_arm(ancestors, preferred)))
            return
        values = None           # no arm holds it: the loss below
    arm = _fitting_arm(arms, values) if values else None
    if arm is None:
        _ambiguous_arm_loss(ds, elem, losses, tag, arms)
        return
    elem.VR = arm


def _named_arm(ancestors, resolved):
    """The arm the source's header names, or None if it names none.

    `resolved` is the arm already chosen; it is returned when any
    ancestor declares Pixel Representation, and None otherwise.
    """
    # For the `US or SS` family the resolved arm *is* what a declared
    # Pixel Representation names -- pydicom's rule and this module's are
    # the same rule. The one thing added is what pydicom's answer cannot
    # carry: whether any ancestor declares the element at all.
    if _pixel_representation(ancestors) is None:
        return None
    return str(resolved)


def _veto_ambiguous_arm(elem, ds, arms, losses, rows, named):
    """Refuse an arm the value does not fit, and say so.

    For a `US` or `SS` element whose values the arm cannot hold: switches
    to the other arm and appends its clause to `rows`, or, when no arm
    holds them, drops the element with a `DATA_LOSS` entry on `losses`.
    """
    # pydicom resolves the `US or SS` family from Pixel Representation,
    # which is the better answer whenever the value fits it. A Modality
    # LUT Descriptor whose first-mapped value is negative over unsigned
    # pixels is a source contradicting its own header, and writing the arm
    # the header names costs the whole file: `struct.error: 'H' format
    # requires 0 <= number <= 65535`, raised inside `dcmwrite`.
    vr = str(elem.VR)
    if vr not in ("US", "SS"):
        return
    tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
    values = _int_values(elem.value)
    if not values or _fitting_arm([vr], values) is not None:
        return
    other = _fitting_arm([a for a in arms if a != vr], values)
    if other is None:
        # No arm holds the value, so the same answer the unresolved path
        # gives: one element's `DATA_LOSS` row, never the file's failure.
        # Spelled out rather than left as a bare `return` so the
        # postcondition is structural -- an element kept here would leave
        # with a VR no writer can serve, and `save_as` would raise
        # `OSError` for the whole file, from inside the code that exists
        # to prevent it. Nothing on the export path reaches it:
        # `_merge`'s `_numeric_arm` refuses such a value first, for a
        # top-level and a nested element and for a tabulated and an
        # omitted tag.
        _ambiguous_arm_loss(ds, elem, losses, tag, arms)
        return
    elem.VR = other
    rows.append(_ambiguous_veto_clause(tag, other, named))


#: The largest value an Explicit VR element with a 2-byte length can hold.
_SHORT_LENGTH_MAX = 0xFFFF

#: Bytes per value of the numeric VRs with a 2-byte Explicit VR length, for
#: `_relabel_long_short_length_values`' cheap pre-filter.
_SHORT_LENGTH_WIDTHS = {"US": 2, "SS": 2, "UL": 4, "SL": 4, "FL": 4,
                        "FD": 8, "AT": 4}


def _could_exceed_short_length(vr, value) -> bool:
    """Whether `value` under `vr` can encode to more than 0xFFFF bytes.

    A pre-filter only, so the encode runs on candidates alone: a numeric VR
    is weighed by its count, anything else by its characters at the widest
    an encoding can make one (4 bytes). Never False for a value that does
    exceed.
    """
    many = isinstance(value, (list, tuple, MultiValue))
    width = _SHORT_LENGTH_WIDTHS.get(vr)
    if width is not None:
        return (len(value) if many else 1) * width > _SHORT_LENGTH_MAX
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value) > _SHORT_LENGTH_MAX
    chars = (sum(len(str(item)) + 1 for item in value) if many
             else len(str(value)))
    return chars * 4 > _SHORT_LENGTH_MAX


def _relabel_long_short_length_values(ds, corrections, *, encodings=None,
                                      within="") -> None:
    """Write every value too long for its VR's 2-byte length as `UN`, and say so (#692).

    Under an Explicit VR syntax, an element whose VR has a 2-byte length
    (pydicom's `EXPLICIT_VR_LENGTH_16`) holds at most 65535
    bytes. pydicom relabels a longer one `UN` inside `dcmwrite`, as PS3.5
    6.2.2 provides, but warns in the export worker, a spawned process, so
    the caller never heard of it. This does the same relabel first --
    `UN`, the value's own bytes in Implicit VR Little Endian encoding,
    which is what pydicom writes -- and appends one INFO note per element.
    Call it on a dataset written under an Explicit VR syntax only, after
    every ambiguous VR is resolved.

    Args:
        ds (pydicom.Dataset): The dataset, edited in place; sequence items
            are walked.
        corrections (list): Where each note goes.
        encodings: The character sets text is encoded with; the dataset's
            own when None.
        within (str): The enclosing sequence path, for the note.
    """
    # Keyed on the VR and the encoded length, never on pydicom's warning
    # text (`_read_element`'s rule). The encode is pydicom's own writer
    # into a scratch buffer, so the bytes are the ones `dcmwrite` would
    # have written under the `UN` it chose;
    # `test_our_relabel_writes_the_bytes_pydicom_would` compares them.
    if encodings is None:
        encodings = getattr(ds, "_character_set", None) or default_encoding
    for elem in list(ds):
        vr = str(elem.VR)
        tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
        if vr == "SQ":
            for index, item in enumerate(elem.value or []):
                path = (f"{within} > ({tag}) item {index}" if within
                        else f"({tag}) item {index}")
                _relabel_long_short_length_values(
                    item, corrections, encodings=encodings, within=path)
            continue
        # Membership in the 2-byte set, never absence from the 4-byte one:
        # an ambiguous spelling is in neither, and Pixel Data reaches here
        # as `OB or OW` under compression (`_compress_j2k` assigns it to a
        # dataset with no element, and pydicom settles the VR only inside
        # `dcmwrite`). Weighed as 2-byte, a stream over 65535 bytes was
        # relabelled `UN` and written with an undefined length, a file
        # pydicom cannot read back -- every compressed export over 64 KiB
        # of stream, found by the fingerprint retake.
        if (vr not in EXPLICIT_VR_LENGTH_16 or elem.is_empty
                or not _could_exceed_short_length(vr, elem.value)):
            continue
        buffer = DicomBytesIO()
        buffer.is_little_endian = True
        buffer.is_implicit_VR = True
        write_data_element(buffer, elem, encodings=encodings)
        # Tag (4) and 4-byte length (4): the rest is the value.
        value = buffer.getvalue()[8:]
        if len(value) <= _SHORT_LENGTH_MAX:
            continue
        where = f"{within} > " if within else ""
        # A private `LO` -- the multi-valued text `_fallback_multivalue`
        # writes for a caller's list, or a recorded private `LO` -- is
        # written `UC` instead (#901): Unlimited Characters is a text VR of
        # VM 1-n with a 4-byte Explicit VR length, so it holds the same
        # values whole, and this library reads it back as text with no size
        # gate. As `UN` it had no dictionary VR to decode under on
        # re-ingest and was dropped. Private only: a standard `LO` keeps
        # `UN`, which re-ingest decodes under the dictionary's `LO`, where
        # `UC` would be a VR its dictionary does not give. `LO` only: any
        # other recorded private VR is the source's, and stays.
        if vr == "LO" and elem.tag.group % 2:
            ds[elem.tag] = DataElement(elem.tag, "UC", elem.value)
            corrections.append(
                f"{where}{tag} (LO, {len(value)} bytes) is written as UC: an "
                f"Explicit VR LO element can hold at most 65535 bytes (PS3.5 "
                f"6.2.2), and UC holds the same values with a 4-byte length; "
                f"this library reads them back as UC.")
            continue
        ds[elem.tag] = DataElement(elem.tag, "UN", value)
        corrections.append(
            f"{where}{tag} ({vr}, {len(value)} bytes) is written as UN: an "
            f"Explicit VR {vr} element can hold at most 65535 bytes (PS3.5 "
            f"6.2.2). The bytes are the value's own, in Implicit VR Little "
            f"Endian encoding, {_read_back_words(elem.tag, vr, len(value))}.")


def _encapsulated_document_length(ds, corrections) -> None:
    """Make Encapsulated Document Length describe the document `ds` carries (#757).

    PS3.3 C.24.2, Encapsulated Document Length (0042,0015), Type 3: "The
    length of the Encapsulated Document stream, not including any trailing
    padding added for encapsulation as a DICOM object. If present, shall
    be equal to the Value Length if even, or one less than the Value
    Length if odd." When the element is present it is kept if it says
    that of the Encapsulated Document (0042,0011) in `ds`, rewritten to
    that document's length otherwise, and deleted when `ds` holds no
    document. It is never added. Top level only: the module is the
    instance's.

    Args:
        ds (pydicom.Dataset): The dataset as it will be written, after
            every merge; edited in place.
        corrections (list): Where the INFO note goes for a rewrite or a
            removal.
    """
    # The document changes under the length without the length being
    # anyone's rule: `basic@2026c` writes a two-byte dummy over (0042,0011)
    # (Table E.1-1, D) and no row of the table names (0042,0015); a
    # document over the retention limit is dropped at ingest; a caller
    # sets another. So the length is derived here, from the bytes about to
    # be written, for every configuration alike -- which is why it is not
    # a `CONFIG_VERSION` matter (owner ruling Q4 A) -- and whatever a rule
    # wrote on (0042,0015) itself: the standard says "shall be equal"
    # (Q3 A). A rule that removed the element is honoured by the first
    # line, since nothing is added.
    if 0x00420015 not in ds:
        return
    held = ds[0x00420015].value
    # Read leniently: anything that is not one integer disagrees.
    declared = held if isinstance(held, int) and not isinstance(held, bool) \
        else None
    said = (f" {held}" if declared is not None
            else ", which holds no value," if held in (None, "", b"")
            else f" {held!r}")
    if 0x00420011 not in ds:
        del ds[0x00420015]
        corrections.append(
            f"(0042,0015) Encapsulated Document Length{said} is not "
            f"written: the file carries no Encapsulated Document "
            f"(0042,0011) for it to describe.")
        return
    value = bytes(ds[0x00420011].value or b"")
    length = len(value)
    # A value read from a file holds its pad byte, so a length one less
    # than an even value ending in NUL is the conformant odd-length
    # document. One less than a value ending in anything else is a
    # document byte uncounted. A caller's odd-length value has no pad yet
    # (the writer adds it), and its own length is the answer.
    if declared == length or (declared == length - 1 and length % 2 == 0
                              and value[-1:] == b"\x00"):
        return
    ds[0x00420015] = DataElement(0x00420015, "UL", length)
    corrections.append(
        f"(0042,0015) Encapsulated Document Length{said} does not describe "
        f"the {length}-byte Encapsulated Document (0042,0011) written; "
        f"written as {length} (PS3.3 C.24.2).")


#: The VRs `populate_attrs` holds as bytes and weighs against the retention
#: limit when the file states them: its `BINARY_VRS` arm, and `UN`.
_DROPPED_OVER_THE_LIMIT_VRS = frozenset(_BINARY_VR_WORD) | {"UN"}


def _said_dropped_on_re_ingest(ds, corrections, *, encodings=None,
                               within="") -> None:
    """Say each private value written that this library's own ingest drops (#921).

    `populate_attrs` holds a private value as bytes, and drops it over its
    retention limit (`_retention_limit_for`) with a `DATA_LOSS` row, in two
    cases: the file states a binary VR or `UN` for it, or states none
    (#740). A caller's `set_attr` can put such a value in the graph, and
    the export writes it as asked. This appends one INFO note per element
    saying so; it edits nothing. Call it before
    `_relabel_long_short_length_values`, after every ambiguous VR is
    resolved.

    Every file the export writes states each VR (Explicit VR Little
    Endian or JPEG 2000, #1107), so only a binary VR or `UN` is weighed.
    Its Implicit VR arm, where every private element was weighed because
    the file stated none, was deleted with the last Implicit VR write.

    Args:
        ds (pydicom.Dataset): The dataset about to be written; sequence
            items are walked.
        corrections (list): Where each note goes.
        encodings: The character sets text is encoded with; the dataset's
            own when None.
        within (str): The enclosing sequence path, for the note.
    """
    # **Before the relabel, and the two never speak of one element.** Under
    # Explicit VR this notes binary VRs only, and the relabel acts on the
    # 2-byte-length VRs only, a disjoint set; run after it, this would see
    # #692's `UN` and say a second time what that note already says, and
    # miss that #901's `UC` is kept.
    #
    # Private data elements only (odd group, element 0x1000 and above). A
    # private creator is read as `LO` whatever the syntax; a standard
    # element has a dictionary VR to be read back under, and an even-group
    # binary value over its limit is a known limit of this note, not
    # covered here.
    if encodings is None:
        encodings = getattr(ds, "_character_set", None) or default_encoding
    for elem in list(ds):
        vr = str(elem.VR)
        tag = f"{elem.tag.group:04x},{elem.tag.element:04x}"
        if vr == "SQ":
            # A sequence is restored as structure on re-ingest, never
            # weighed; its items' own elements are.
            for index, item in enumerate(elem.value or []):
                path = (f"{within} > ({tag}) item {index}" if within
                        else f"({tag}) item {index}")
                _said_dropped_on_re_ingest(
                    item, corrections, encodings=encodings, within=path)
            continue
        if (elem.tag.group % 2 != 1 or elem.tag.element < 0x1000
                or elem.is_empty):
            continue
        # The file states each VR, and ingest weighs only the ones it
        # holds as bytes; a `UT`, a `UC` or a number list is read back
        # under its VR whatever its size.
        if vr not in _DROPPED_OVER_THE_LIMIT_VRS:
            continue
        limit = _retention_limit_for(tag)
        if isinstance(elem.value, (bytes, bytearray, memoryview)):
            # As written: an odd length is padded to an even one, and the
            # padded length is what re-ingest weighs.
            value = bytes(elem.value)
            value += b"\x00" * (len(value) % 2)
        elif not _could_exceed_short_length(vr, elem.value):
            # The relabel's pre-filter serves here: every encoded length
            # is even, so over 65534 and over 0xFFFF are one test.
            continue
        else:
            buffer = DicomBytesIO()
            buffer.is_little_endian = True
            buffer.is_implicit_VR = True
            write_data_element(buffer, elem, encodings=encodings)
            # Tag (4) and 4-byte length (4): the rest is the value.
            value = buffer.getvalue()[8:]
        if len(value) <= limit:
            continue
        # Bytes that re-parse byte-exactly as a sequence are restored as
        # one before any size gate (`populate_attrs`), wherever the file
        # leaves the VR unknown, which in a file stating each VR is `UN`.
        # Saying those are dropped would be false.
        if (vr == "UN" and value.startswith(_ITEM_TAG_LE)
                and _sequence_from_un_bytes(value, elem.tag,
                                            encodings) is not None):
            continue
        where = f"{within} > " if within else ""
        corrections.append(
            f"{where}{tag} ({vr}, {len(value)} bytes) is written as it "
            f"stands: this library's ingest drops a binary value over "
            f"{limit} bytes with a DATA_LOSS row.")


def _read_back_words(tag, vr, length) -> str:
    """What the #692 note may say about re-ingesting a relabelled value.

    Only what `populate_attrs` does with it. A standard tag whose
    dictionary VR is the one written, and not binary, is decoded under it
    (`_standard_un_decoded`) and kept: no size limit applies to a numeric
    or text value. Anything else stays `UN` bytes and meets the binary
    retention limit for its tag (`_retention_limit_for`): a private tag
    other than `LO` (no dictionary VR that ingest reads: a `UN` is the file
    stating none, and a known creator's is held as `UN` too, #740; review
    of #900 F2; a private `LO` is
    written `UC` instead, #901, and has its own note) always exceeds the
    65534 bytes it meets; an ambiguous one such as LUT Data (gated as its
    `OW` twin, F6) is kept up to its own ceiling (#902), which `length`
    may or may not exceed.
    """
    try:
        named = None if tag.group % 2 else dictionary_VR(tag)
    except KeyError:
        named = None
    if named == vr:
        return f"and this library reads them back under {vr}"
    limit = _retention_limit_for(f"{tag.group:04x},{tag.element:04x}")
    if length <= limit:
        return ("and this library keeps them on re-ingest as bytes, up to "
                f"{limit} bytes for this tag")
    return ("and this library holds them as UN bytes on re-ingest, which "
            f"drops a UN over {limit} bytes with a DATA_LOSS row")


#: The lowest value whose signed and unsigned 16-bit readings differ.
_US_SS_SIGN_BIT = 0x8000


def _held_unsigned_without_a_declarer(elem, ds) -> List[int]:
    """The values of a `US or SS` element read unsigned with nothing to say so (#700).

    For an element read under Implicit VR -- the caller checks that -- whose
    dictionary VR is `US or SS`, when neither `ds` nor any ancestor
    (`_pixel_rep`, which pydicom and `populate_attrs` stamp into every
    item) declares Pixel Representation: the values at or above 32768,
    where the unsigned reading pydicom fell back to and a signed one
    differ. Below that the two agree, and nothing was ambiguous.

    Args:
        elem: The element as read.
        ds: The dataset holding it.

    Returns:
        List[int]: The values held unsigned that a signed reading takes
        otherwise; empty when there is nothing to say.
    """
    if elem.tag.group % 2:
        return []
    try:
        if dictionary_VR(elem.tag) != "US or SS":
            return []
    except KeyError:
        return []
    if ("PixelRepresentation" in ds
            or getattr(ds, "_pixel_rep", None) is not None):
        return []
    values = (list(elem.value)
              if isinstance(elem.value, (list, tuple, MultiValue))
              else [elem.value])
    return [int(v) for v in values
            if isinstance(v, numbers.Integral) and int(v) >= _US_SS_SIGN_BIT]


def _ambiguous_unsigned_words(path, tag, held) -> str:
    """The ingest `WARNING` sentence for #700's values.

    Opens as the export's ambiguous-VR row does, so the Explicit VR twin's
    row and this one read alike in the report. No path to a file and no
    identifier: the caller prefixes the SOP Instance UID.
    """
    where = f" in {_item_path_words(path)}" if path else ""
    unsigned = ", ".join(str(v) for v in held)
    signed = ", ".join(str(v - 0x10000) for v in held)
    return (f"Ambiguous value representation ({tag}){where}: read from an "
            f"Implicit VR source with no Pixel Representation declared "
            f"anywhere above it, and held unsigned as {unsigned}, which a "
            f"signed reading takes as {signed}. The bytes are exported "
            f"unchanged.")


def _standard_un_decoded(elem, encoding):
    """A standard element read as `UN`, decoded under its dictionary VR, or None (#692).

    pydicom decodes a `UN` of known VR only up to 0xFFFF bytes, so a longer
    one -- which is how an Explicit VR writer, this library's compressed
    export included, must spell a long US list or FD list (PS3.5 6.2.2) --
    arrives as bytes. Decoded here as Implicit VR Little Endian, which is
    what a `UN` value is, it takes the generic arm, as the Implicit VR
    source of the same file did.

    Args:
        elem: The `UN` element, little-endian bytes.
        encoding: The dataset's character set, for text.

    Returns:
        The decoded element, or None when the tag has no single dictionary
        VR that is not binary or a sequence, or the bytes do not decode.
    """
    # Not for a private tag (no dictionary VR), an ambiguous VR (nothing
    # here says which arm; see below for the `OW`-armed ones), a sequence (`_sequence_from_un_bytes` is the
    # private-sequence route) or a binary VR (the binary gate weighs it).
    try:
        vr = dictionary_VR(elem.tag)
    except KeyError:
        return None
    # An ambiguous VR with an `OW` arm -- LUT Data (0028,3006) `US or OW`,
    # the retired Gray LUT Data (0028,1200) `US or SS or OW` -- is NOT
    # decoded, by owner ruling (review of #900, F6): its `UN` spelling
    # over the limit then meets the `UN` size gate below, and is dropped
    # with the same `DATA_LOSS` row its `OW` spelling draws from the
    # binary gate. Decoding it on the `US` arm kept 80,000 bytes spelled
    # `UN` that the same bytes spelled `OW` lost. Both gates read LUT
    # Data's own ceiling (`_retention_limit_for`, #902), so the two
    # spellings still meet one limit.
    if (vr in AMBIGUOUS_VR or vr == "SQ"
            or vr in ("OB", "OW", "OF", "OD", "OL", "OV", "UN")):
        return None
    raw = bytes(elem.value)
    try:
        return convert_raw_data_element(
            RawDataElement(elem.tag, vr, len(raw), raw, 0, True, True),
            encoding=encoding)
    except Exception:  # pylint: disable=broad-exception-caught
        # Falls through to the `UN` size gate and its row, as before.
        return None


def _float_of(member):
    """A `Decimal` a float can hold as that `float`; anything else itself."""
    # Two tests, and each has a value only it catches. `is_finite()` first,
    # because `float(Decimal("sNaN"))` raises and this runs outside the
    # per-element `try`. Then the float's own: `Decimal("1e400")` is finite
    # and `float()` of it is `inf`, with no error, and no float equals it.
    # Converted, it would be written `LO inf` under a private tag with no
    # row, where the `Decimal` is dropped with one; so it stays a `Decimal`
    # and nothing new is written silently (owner ruling on #938).
    if type(member) is Decimal and member.is_finite():
        as_float = float(member)
        if isfinite(as_float):
            return as_float
    return member


def _export_value(value):
    """`value` as the Python value it equals, for the writer.

    A numpy bool, integer or float becomes its Python twin
    (`entities._python_value`: a scalar, a 0-d array, or one held directly
    by a `list` or `tuple`), a `tuple` becomes the `list` it equals, and a
    `Decimal` a float can hold, alone or directly in a list, becomes that
    `float` (a non-finite one, and one past a float's range, stays a
    `Decimal`), and a `bytearray`, alone or directly in a list, becomes
    the `bytes` it equals. Everything else is returned **as the same
    object**: a source's
    `DSfloat`, `IS` and `DSdecimal` (so `original_string` survives),
    `MultiValue`, bytes, a list of plain Python values, and the numpy
    values #926 says are not numbers. Never raises.

    Args:
        value: An attribute value, as the graph holds it.

    Returns:
        The value to write: the twin, a new list, or `value` itself.
    """
    # #938, #979, #940. `set_attr` and the store each give the graph one
    # representation; a value written around the entity
    # (`attributes[tag] = value`), or held by a hand-built graph, met
    # neither, and `_merge`'s readers each asked it a different type
    # question (`isinstance(v, (int, float))`, `float`, `numbers.Real`,
    # `numbers.Integral`, and pydicom's own). So one store exported two
    # ways, live and reopened. This is the one answer, in front of all of
    # them.
    #
    # - **`_python_value` is the only converter of a numpy value.** Its
    #   kind test, masked test and twin-type test are not restated here.
    # - **`type(...) is`, never `isinstance`.** pydicom's `DSdecimal` is a
    #   `Decimal` subclass carrying `original_string`: `isinstance` would
    #   make a source DS a bare float and re-spell it. A `MultiValue` is
    #   not a `list` and is never scanned, which is what a live ingest
    #   holds for every multi-valued element.
    # - **It never raises**, because `_merge` calls it outside the
    #   per-element `try`, where a raise costs the file and not the
    #   element. `float(Decimal("sNaN"))` raises, hence `is_finite()` in
    #   `_float_of`; a `Decimal` left unconverted takes the answer it
    #   always had.
    # - **One level deep, and exact containers only**, as `_python_value`
    #   is (`type(value) in (list, tuple)`). What is NOT covered, and
    #   exports as it did before: a list or tuple inside a list or tuple
    #   (`[[np.int64(1)]]`, `[(1, 2)]`, `((1, 2), (3, 4))`), and a
    #   subclass of either (a namedtuple). For those a live export can
    #   still differ from the Python twin's and from a reopened one:
    #   `[[np.int64(1)]]` under LO is written as 8 raw bytes where
    #   `[[1]]` fails the file, and a namedtuple under FD fails the file
    #   where the list a reopened store holds is written. Nothing reads a
    #   nested list as a value, so there is no right answer to convert
    #   it to; #926 ruled the same for `set_attr`.
    # - **Under `AT`, one tag stays one tag**: `_merge` hands a 2-tuple of
    #   integers back as a tuple (`_one_tag`), because as the list it
    #   equals pydicom reads it as two tags.
    # - **The tuple stays a tuple in the graph** (#926 pins `set_attr`
    #   storing the object given); the store already writes it as a list,
    #   and this is the exporter agreeing with the store.
    # - **A `bytearray` is the `bytes` it equals** (X5): `bytearray(b'AB')
    #   == b'AB'`. Handed to pydicom as it was, it failed the whole file
    #   under 13 text VRs (pydicom iterates it as ints) and was written
    #   `65\66` under IS and DS, while the same bytes were written as
    #   given. Exact type, as for the rest: a caller's subclass of
    #   `bytearray` takes the answer it always had.
    # - **The first test is only a fast path**, and no export can show
    #   it go: without it the answer is the same and slower. A reopened
    #   store hands back a plain list for a multi-valued element, 65,536
    #   ints for a `US` LUT Data or a list of `DSfloat` for a DS, and the
    #   two scans below cost about 6 ms on such a list where one C-level
    #   pass over its types costs 0.5 ms (measured in the PR for #938). `type(value) is list`, because a
    #   tuple must still be converted; an allowlist, so a type nobody
    #   thought of takes the slow path, never the wrong one. The set is
    #   `entities._PLAIN_TYPES`, which `_python_value` reads too (#1004).
    if type(value) is list and set(map(type, value)) <= entities._PLAIN_TYPES:
        return value
    value = _python_value(value)
    if type(value) is tuple:
        value = list(value)
    if type(value) is Decimal:
        return _float_of(value)
    if type(value) is bytearray:
        return bytes(value)
    if type(value) is list and any(type(member) in (Decimal, bytearray)
                                   for member in value):
        return [_bytes_or_float_of(member) for member in value]
    return value


def _bytes_or_float_of(member):
    """A `bytearray` as the `bytes` it equals; anything else as
    `_float_of` hands it back."""
    return bytes(member) if type(member) is bytearray else _float_of(member)


def _one_tag(given, value):
    """Under `AT`: `value`, or the 2-tuple `given` was when it names one tag.

    Args:
        given: The value as the graph holds it.
        value: `_export_value(given)`.

    Returns:
        `tuple(value)` when `entities._one_tag_of(given)` names one tag:
        `given` is exactly a `tuple` of two integers from 0 to 0xFFFF
        (numpy ones as their Python twins) or of two `str`. `value`
        otherwise.
    """
    # Owner ruling on #1009 (finding 2). `(0x0018, 0x1063)` is pydicom's
    # ordinary spelling of ONE tag, and `[0x0018, 0x1063]` of two,
    # `(0000,0018)` and `(0000,1063)`. "A tuple is the list it equals"
    # is therefore false under this one VR: converted, a tag a caller
    # wrote was exported as two others with no row.
    #
    # - **Whatever pydicom reads as one tag stays one tag** (owner ruling
    #   on the delta review of #1009, finding 4): pydicom's `Tag` takes a
    #   pair when "both arguments [are] the same type and str or int",
    #   and each half is at most 0xFFFF. So `isinstance`, not
    #   `type(...) is`: `(MyIntEnum.GROUP, 0x1063)` and `(True, 7)` are
    #   pairs of integers, and `("0018", "1063")` is the hex-string pair.
    # - **A pair of full tags is two tags** (X5, #1026). Pydicom does not
    #   read `(BaseTag(0x00181063), BaseTag(0x00181064))` as one tag: it
    #   refused it (`OverflowError`) and the element was dropped, while
    #   the list it equals wrote both tags. The 16-bit bound makes it
    #   that list.
    # - **One question, asked by the store too** (#1016):
    #   `entities._one_tag_of` is the test, so the store saves exactly
    #   the pairs this function keeps, as the one tag each names, and a
    #   reopened export writes the tag the live one writes.
    # - **Every other tuple is the list it equals**, as under every other
    #   VR: a tuple of 2-tuples (several tags either way), a 3-tuple, a
    #   pair of floats, a mixed pair. The AT gate
    #   (`_refuse_what_the_vr_cannot_hold`) then refuses what names no
    #   tag.
    # - **A `str` pair is kept whether or not pydicom can read it**, as
    #   it always was: pydicom then raises inside `_merge`'s `try`.
    # - **Read from `value`**, so `(np.uint16(0x18), np.uint16(0x1063))`
    #   is the tag its twin is; pydicom refuses the numpy pair itself.
    # - **One rule for a standard tag and a private tag recorded AT**
    #   (#1201, owner ruling Q3 A). Until then every pair of two integers
    #   under a private AT stayed the tuple, was refused by the
    #   recorded-VR gate and was written as LO text under the re-VR row,
    #   while the store saved its list and a reopened export wrote two
    #   group-0000 tags with no row. `_merge`'s private arm hands the gate
    #   the `int` this keeps a tuple for, because the gate refuses a
    #   tuple.
    if type(given) is not tuple or len(given) != 2 or type(value) is not list:
        return value
    if (_one_tag_of(given) is not None
            or all(isinstance(part, str) for part in value)):
        return tuple(value)
    return value


def _is_an_array_of_text(array):
    """Whether numpy array `array` holds text and nothing else.

    A `U` or `S` dtype does; an `object` array does when every member is a
    `str` or `bytes`.
    """
    if array.dtype.kind in "US":
        return True
    return array.dtype.kind == "O" and all(
        isinstance(member, (str, bytes)) for member in array.flat)


#: The standard VRs whose value is text and whose writer pydicom runs at
#: `dcmwrite`: its text VRs less IS and DS, which take numbers and have
#: arms of their own in `_merge`.
_TEXT_VRS = frozenset({"AE", "AS", "CS", "DA", "DT", "TM", "LO", "LT", "PN",
                       "SH", "ST", "UC", "UI", "UR", "UT"})


#: pydicom's value classes that carry a file's own text in
#: `original_string`: what ingest hands back for an element the file
#: wrote under IS or DS, live and, through #662's tagged text, after a
#: reopen. Exact types (`type(...) in`): a caller's subclass is not one.
_FILES_NUMBER_TYPES = frozenset({pydicom.valuerep.IS, pydicom.valuerep.ISfloat,
                                 pydicom.valuerep.DSfloat,
                                 pydicom.valuerep.DSdecimal})


def _carries_the_files_text(atom) -> bool:
    """Whether `atom` is one of pydicom's IS or DS values holding the text
    a file wrote (a `str` `original_string`)."""
    return (type(atom) in _FILES_NUMBER_TYPES
            and isinstance(getattr(atom, "original_string", None), str))


def _file_text_under_a_text_vr(vr, value):
    """`value`, with each of pydicom's IS or DS values that carries a
    file's text replaced by that text, under a text VR (#1017).

    Args:
        vr (str): The element's VR.
        value: The value, after `_export_value`.

    Returns:
        `value` itself when `vr` is not in `_TEXT_VRS` or nothing is
        replaced; otherwise the text, or a new list.
    """
    # #1017, owner ruling Q3 (2026-11-22): one rule for all fifteen text
    # VRs. A file that wrote a text tag under IS or DS hands ingest an
    # `IS` or a `DSfloat` carrying the file's own text. pydicom's DA, DT
    # and TM writers write that text; under the other twelve the value
    # failed the whole file at `dcmwrite` (`object of type 'IS' has no
    # len()`) or, under PN and UI, was lost in pydicom's words. The
    # tie-breaker's closest honest output is the file's own text, written
    # under the dictionary's VR with no row, as DA, DT and TM already
    # were; under those three the bytes are the same.
    #
    # - **Only with a `str` `original_string`.** `IS(7)` or `DSfloat(1.5)`
    #   built in code carries none, is a caller's number, and is the text
    #   gate's to refuse.
    # - **One level deep**, as the rest of `_merge`'s readers. A
    #   `MultiValue` of them becomes a list of text.
    # - **Never writes `attrs`**: it rebinds `_merge`'s local.
    if vr not in _TEXT_VRS:
        return value
    if isinstance(value, (list, MultiValue)):
        if not any(_carries_the_files_text(atom) for atom in value):
            return value
        return [atom.original_string if _carries_the_files_text(atom)
                else atom for atom in value]
    if _carries_the_files_text(value):
        return value.original_string
    return value


def _refuse_a_number_as_text(vr, value):
    """Raise when `value`, about to be written under text VR `vr`, holds a
    number, or a list member that is several values.

    Each atom (the value, or each member of a `list` or `MultiValue`) is
    refused when it is a number (`numbers.Number`: a caller's `int`,
    `float`, `bool`, `complex`, `Decimal` or `Fraction`, a subclass of
    one such as an `IntEnum`, and pydicom's `IS` or `DSfloat` built in
    code), or a numpy scalar that is not text, or a numpy array that is
    neither empty nor an array of text. Under a 1-n text VR, a member of
    a list that is a `str` holding a backslash is refused too. Everything
    else passes, as it always has: text, bytes, `None`, pydicom's
    `PersonName`, a `date` in a DA, and pydicom's IS and DS values that
    carry a file's text (`_file_text_under_a_text_vr` has made those
    text before `_merge` asks).

    Args:
        vr (str): One of `_TEXT_VRS`.
        value: The value, after `_export_value`.

    Raises:
        TypeError: Naming the atom's type and the VR, never the value.
            Raised inside `_merge`'s per-element `try`, so it becomes that
            element's `DATA_LOSS` row.
    """
    # #939, owner ruling Q1 A. pydicom accepts `7` under LO at `add_new`
    # and raises in `filewriter.write_text` when the dataset is written,
    # past `_merge`'s per-element `try`: one `set_attr("0008,1090", 7)`
    # failed the whole file. PN and UI raised at `add_new` already and
    # lost one element; the other thirteen now do what those two did, and
    # all fifteen say this sentence.
    #
    # - **The type only.** Not `_value_fits_vr`: its caps and format
    #   checks would drop source values that export today (an LO past 64
    #   characters, a DA that names no date).
    # - **`numbers.Number`, with one exemption** (X5, #986's subclass
    #   half). The exact-type test this replaced could not tell a
    #   caller's `IntEnum` from pydicom's `IS`, so the subclass passed
    #   and failed the whole file at `dcmwrite`, while the same store
    #   reopened held the plain number and lost one element. The
    #   exemption is a value that carries a file's text
    #   (`_carries_the_files_text`): review of #1009 found a file that
    #   wrote Acquisition Time under `DS` losing an element that had
    #   always been written. Since #1017 such a value reaches here as
    #   its text; the exemption keeps this function's answer the same
    #   for a direct caller.
    # - **A file's own US, SS, UL, SL, FL or FD value IS this gate's**
    #   (owner ruling of 2026-10-09). pydicom builds a plain `int` or
    #   `float` for those, ingest records a wire VR for odd groups only,
    #   and the store writes a bare number: after ingest, and after a
    #   reopen, nothing in the graph tells a file that stated `US 42`
    #   for an LO tag from `set_attr(tag, 42)` (measured in the PR for
    #   #1009). So it loses that one element under this row, as a
    #   caller's number does, where the whole file failed before the gate.
    # - **A member holding a backslash is several values** (#1014, owner
    #   ruling Q6). `["A\\B", "C"]` under LO was written as three values
    #   where the graph holds two members, with no row. A bare `str`
    #   holding a backslash is still the caller's multi-value spelling,
    #   and a VM-1 VR (`_VM_ONE_TEXT_VRS`) holds a backslash as text.
    #   `bytes` are the wire value and are not looked into (owner ruling
    #   Q2). No configuration reaches it: a REPLACE value is one `str`,
    #   and SCRUB removes text and adds no backslash.
    # - **`str` and `bytes` are tested first**: `np.str_` and `np.bytes_`
    #   are text and an `np.generic` at once.
    # - **An array of text is text** (delta review of #1009, finding 5):
    #   `np.array(["ORIGINAL", "PRIMARY"])` under CS was always written
    #   `ORIGINAL\PRIMARY`, and refusing every `np.ndarray` lost it under
    #   a row saying text is not text. `_is_an_array_of_text` lets it by,
    #   to do what it did; an array holding any number is still refused.
    # - **An empty array holds no number**, whatever its dtype
    #   (`np.array([])` is float64), so it passes, to be what it was: a
    #   zero-length element under LO, as the empty list is, and pydicom's
    #   own refusal under PN, UI and DA (second delta review, N4).
    # - **One level deep**: a list inside the list is not looked into,
    #   as `_export_value` does not look into it.
    # - **Dropped, not written as `str(value)`**: `'7'` is no date, time
    #   or UID, and `'True'` is nobody's Code String.
    # - **No value in the message.** The row is read by people the value
    #   may not be for; the tag, the type and the VR locate it.
    several = isinstance(value, (list, MultiValue))
    atoms = value if several else (value,)
    for atom in atoms:
        if isinstance(atom, str):
            if several and "\\" in atom and vr not in _VM_ONE_TEXT_VRS:
                raise TypeError(
                    f"a member holding a backslash is several values, and "
                    f"{vr} holds one per member")
            continue
        if isinstance(atom, bytes):
            continue
        if isinstance(atom, np.ndarray) and (
                atom.size == 0 or _is_an_array_of_text(atom)):
            continue
        if _carries_the_files_text(atom):
            continue
        if isinstance(atom, (numbers.Number, np.generic, np.ndarray)):
            raise TypeError(f"a {type(atom).__name__} is not text, and {vr} "
                            f"holds text")


#: The text VRs pydicom 3.0.2 encodes in its `default_encoding` (ISO 8859-1)
#: whatever the file's Specific Character Set `(0008,0005)` says, and
#: whose `bytes` `add_new` decodes as UTF-8. Measured (X6 brief, `p_enc`):
#: under `ISO_IR 100`, `ISO_IR 192` and no character set alike, a character
#: above U+00FF fails the whole write under each of these. Not `_TEXT_VRS`:
#: under LO, LT, PN, SH, ST, UC and UT pydicom encodes by the character set
#: and writes `?` for what it cannot encode (#1212, not this gate's).
#: DS and IS joined by owner ruling of 2026-11-30 (#1217 (b)): a `str` of
#: non-ASCII Unicode digits (fullwidth U+FF11, Arabic-Indic U+0661) is a
#: number to Python's `Decimal` and `int`, and failed the whole file in
#: the backstop's words (`pydicom's writer refused 0018,0050`); it now
#: costs its element. Both configuration doors refuse such a value at load
#: since 2.1 (`config_manager._refused_number_text`), so this is reached by
#: `set_attr`, a pass writing a caller's value, and a private element
#: recorded under DS or IS. Text at or below U+00FF that is not ASCII is
#: the fit gates' (`_ds_text_that_fits`, `_is_value_that_fits`), which run
#: after this one.
_ENCODED_AS_LATIN_1_VRS = frozenset({"AE", "AS", "CS", "DA", "DS", "DT",
                                     "IS", "TM", "UI", "UR"})


def _holds_only_latin_1(text: str) -> bool:
    """Whether every character of `text` is at or below U+00FF."""
    return text.isascii() or max(text) <= "\xff"


def _refuse_text_the_file_cannot_encode(vr, value):
    """Raise when `value`, about to be written under `vr`, is text the
    file cannot encode.

    Only under `_ENCODED_AS_LATIN_1_VRS`. Each atom (the value, or each
    member of a list, tuple or `MultiValue`) is refused when it is a `str`
    holding a character above U+00FF, or `bytes` that do not decode as
    UTF-8, or decode to text holding such a character. `bytes` whose
    UTF-8 text is at or below U+00FF pass: pydicom decodes them and
    writes the text re-encoded in ISO 8859-1, as it always did (owner
    ruling Q7 of 2026-11-25).

    Args:
        vr (str): The VR about to be written.
        value: The value, after `_export_value`.

    Raises:
        ValueError: Naming the VR, never a character, a byte or the
            value. Raised inside `_merge`'s per-element `try`, so it
            becomes that element's `DATA_LOSS` row.
    """
    # #1063, #1037, #1078 (owner rulings of 2026-11-25). pydicom writes
    # these VRs in ISO 8859-1, so a `str` holding a character above U+00FF
    # raises `UnicodeEncodeError` inside `dcmwrite`, past `_merge`'s `try`,
    # and its `tag_in_exception` cannot rebuild that class from one string
    # (`type(exc)(msg)`): the whole file failed with `TypeError: function
    # takes exactly 5 arguments (1 given)`, naming nothing. `add_new`
    # decodes `bytes` under these VRs as UTF-8 (`dataelem._convert`), so
    # `bytes` whose text holds such a character failed the same way, and
    # `bytes` that do not decode lost their element under CPython's
    # sentence, which quotes a byte of the value and its offset. One
    # sentence covers both `bytes` cases.
    #
    # - **Reached** by a caller's `set_attr`, by a pass that wrote a
    #   caller's value, by a source file that states OB for one of these
    #   tags (the store then holds `bytes`, X5's ruling Q2), and by a
    #   configuration's REPLACE value on a private element recorded under
    #   one of these VRs (Q8). Not by a configuration on a standard tag
    #   under these ten: both loaders refuse such a value (under DS and IS
    #   since 2.1, #1217; see the table's comment).
    #   Not by a source file that states the dictionary's VR: pydicom
    #   reads these VRs as ISO 8859-1, so the text it hands back always
    #   re-encodes.
    # - **`isascii()` first**, so the common value is one C-level pass and
    #   the value is never encoded to be judged.
    if vr not in _ENCODED_AS_LATIN_1_VRS:
        return
    atoms = value if isinstance(value, (list, tuple, MultiValue)) \
        else (value,)
    for atom in atoms:
        if isinstance(atom, str):
            if not _holds_only_latin_1(atom):
                raise ValueError(f"a str holding a character above U+00FF "
                                 f"is not text {vr} can hold")
        elif isinstance(atom, (bytes, bytearray)):
            try:
                text = bytes(atom).decode("utf-8")
            except UnicodeDecodeError:
                text = None
            if text is None or not _holds_only_latin_1(text):
                raise ValueError(f"bytes that do not decode as UTF-8 to "
                                 f"text {vr} can hold")


#: The six binary VRs, derived from the word table so there is one list.
_BINARY_VRS = frozenset(_BINARY_VR_WORD)

#: The `struct` format pydicom's writer packs each integer VR with, beside
#: `_INTEGER_VR_RANGE`, so the gate asks the writer's own question.
_INTEGER_VR_PACK = {'US': '<H', 'SS': '<h', 'UL': '<L', 'SL': '<l',
                    'UV': '<Q', 'SV': '<q'}

#: A tag's range, and the largest group or element of a pair.
_AT_MAX, _AT_HALF_MAX = 0xFFFFFFFF, 0xFFFF


def _is_zero_length(value) -> bool:
    """Whether `value` is written as the zero-length element: `None`, or
    an empty `str`, `bytes`, `memoryview`, `list`, `tuple` or
    `MultiValue`."""
    return value is None or (
        isinstance(value, (str, bytes, memoryview, list, tuple, MultiValue))
        and len(value) == 0)


def _refuse_what_the_vr_cannot_hold(vr, value):
    """Raise when `value`, about to be written under standard VR `vr`, is
    one the VR cannot hold.

    - Under a text VR: `_refuse_a_number_as_text`.
    - The zero-length element (`None`, `''`, `[]`) always passes.
    - A numpy value that is not a number (an array, a `datetime64`, a
      `timedelta64`, a complex or masked value) is refused under every
      other VR. `np.str_` and `np.bytes_` are `str` and `bytes`, and are
      judged as those.
    - OB, OW, OF, OD, OL and OV hold `bytes` or a `memoryview`.
    - US, SS, UL, SL, UV and SV hold integers in the VR's range.
    - FL and FD hold numbers their `struct` format packs.
    - AT holds tags: an `int` (not a `bool`) from 0 to 0xFFFFFFFF, a `str`
      (pydicom reads it), or a pair of integers from 0 to 0xFFFF or of
      `str`.
    - IS, DS and the ambiguous VRs have arms of their own in `_merge`;
      only the numpy rule is asked here.

    Args:
        vr (str): The VR about to be written, from the dictionary.
        value: The value, after `_export_value`.

    Raises:
        TypeError: The value, or an atom of it, is not of a type the VR
            holds. Names the type and the VR, never the value.
        ValueError: An integer outside the VR's range, or a number too
            large for FL or FD. Names the type and the VR, never the
            value.
    """
    # The owner's tie-breaker (ruling of 2026-11-20 on #1018): what the
    # exporter cannot write faithfully costs that element under one row,
    # never the file. Raised inside `_merge`'s per-element `try`, so it
    # becomes that element's `DATA_LOSS` row. pydicom accepts each value
    # refused here at `add_new` and raises in `dcmwrite`, past that
    # `try`, so the whole file failed; or it wrote a value that is not
    # the one held, with no row. Since #1197 a plugin is handed the
    # dataset `_merge` built, so without this it was handed the element.
    #
    # - **The writer's own question.** The integer and float families ask
    #   `struct.pack` with the format pydicom's writer uses, all atoms in
    #   one call, and walk the atoms only to name the refusal: a 65,536
    #   entry plain list costs one pass over its types and one pack. Not `_value_fits_vr`: it refuses `bool`,
    #   every tuple, and reads AT as an integer VR, and this arm writes
    #   all three today.
    # - **A numpy value that is not a number** (#1000): `_export_value`
    #   has made every numpy number its Python twin, so what is left is
    #   one `.item()` would misread. pydicom wrote `timedelta64` as its
    #   count, `np.ma.masked` as `nan`, a `complex64` as 0, and any array
    #   under a binary VR as its buffer. Owner ruling Q1 (2026-11-22): an
    #   array under a binary VR is refused too; the caller passes
    #   `.tobytes()`, which says which bytes.
    # - **A binary VR holds bytes** (#1018): a number, a `str`, a list,
    #   a `bool` failed the file. A `bytearray` reaches here as `bytes`
    #   (`_export_value`).
    # - **An integer VR holds integers** (#986): `isinstance(atom, int)`,
    #   so `bool`, an `IntEnum` and a `BaseTag` pass, as they were
    #   written. A whole `float` is refused: pydicom's writer refuses
    #   `7.0`. Out of range is a `ValueError` naming the VR's range,
    #   which is no secret.
    # - **A float VR holds numbers** (#986): what `struct` packs. An int
    #   FL rounds (16777217) and a double FL rounds are FL's nature and
    #   are written as before.
    # - **AT holds tags** (#1026): a float, a `bool`, `None` or a
    #   container of another length was written as group-0000 tags or
    #   failed the file. A lone `bool` is refused; inside a pair it is an
    #   integer, as #1009's delta ruling said of `(True, 7)`. A group-0000
    #   integer is a tag (owner ruling Q4) and is written as it spells.
    # - **No configuration reaches this** (measured for X5): a value-less
    #   REPLACE on a numeric VR is refused at load, AT is always refused,
    #   basic@2026c puts only REMOVE or bytes dummies on these VRs, and
    #   EMPTY's `''` is the zero-length element. So `CONFIG_VERSION`
    #   stays where it is.
    if vr in _TEXT_VRS:
        _refuse_a_number_as_text(vr, value)
        return
    if _is_zero_length(value):
        return
    atoms = value if isinstance(value, (list, MultiValue)) else (value,)
    # A plain list (a reopened store's LUT, say) holds no numpy value, and
    # one C-level pass over its types says so: the per-member test cost
    # about 7 ms on a 65,536-entry list. Only a fast path; the answer is
    # the same without it.
    if not (type(value) is list
            and set(map(type, value)) <= entities._PLAIN_TYPES):
        for atom in atoms:
            if _is_a_numpy_leftover(atom):
                raise TypeError(f"a {type(atom).__name__} is not a value "
                                f"{vr} can hold")
    if vr in _BINARY_VRS:
        if not isinstance(value, (bytes, memoryview)):
            raise TypeError(f"a {type(value).__name__} is not bytes, and "
                            f"{vr} holds bytes")
    elif vr in _INTEGER_VR_PACK:
        _refuse_what_does_not_pack(vr, atoms, _INTEGER_VR_PACK[vr])
    elif vr in _FLOAT_VR_PACK:
        _refuse_what_does_not_pack(vr, atoms, _FLOAT_VR_PACK[vr])
    elif vr == "AT":
        for atom in atoms:
            _refuse_what_names_no_tag(atom)


def _is_a_numpy_leftover(atom) -> bool:
    """Whether `atom` is a numpy value that is not a number: an array
    (masked or not, of any dimension), or a scalar whose dtype is not a
    bool, an integer or a float. `np.str_` and `np.bytes_` are text."""
    # A numpy number `_export_value` left as it was is a `longdouble`
    # whose `.item()` is itself on some platforms (#926's twin-type
    # test). It is a number, and the family arms judge it as one, as
    # they did: IS, DS and FD wrote it, and still do.
    if isinstance(atom, (str, bytes)):
        return False
    if isinstance(atom, np.ndarray):
        return True
    return isinstance(atom, np.generic) and \
        atom.dtype.kind not in entities._NUMPY_NUMBER_KINDS


def _refuse_what_does_not_pack(vr, atoms, fmt):
    """Raise unless `struct` packs every atom with `fmt`, the format
    pydicom's writer uses for integer or float VR `vr`."""
    try:
        struct.pack(f"{fmt[0]}{len(atoms)}{fmt[1]}", *atoms)
        return
    except (struct.error, TypeError, ValueError, OverflowError):
        pass
    if vr in _INTEGER_VR_RANGE:
        low, high = _INTEGER_VR_RANGE[vr]
        for atom in atoms:
            if not isinstance(atom, int):
                raise TypeError(f"a {type(atom).__name__} is not an integer, "
                                f"and {vr} holds integers")
            if not low <= atom <= high:
                raise ValueError(f"an int outside {vr}'s range, {low} to "
                                 f"{high}")
        return
    for atom in atoms:
        try:
            struct.pack(fmt, atom)
        except (struct.error, TypeError, ValueError, OverflowError):
            # An `int` or a `float` that does not pack is past the
            # format's range (`struct` says so as `OverflowError` for a
            # float and as `struct.error` for an int past a double's).
            if isinstance(atom, (int, float)):
                raise ValueError(f"a {type(atom).__name__} too large for "
                                 f"{vr}") from None
            raise TypeError(f"a {type(atom).__name__} is not a number, and "
                            f"{vr} holds numbers") from None


def _refuse_what_names_no_tag(atom):
    """Raise unless `atom` is one of AT's spellings of a tag."""
    if isinstance(atom, str):
        # pydicom reads it, and raises inside `_merge`'s `try` when it
        # cannot, as it always did.
        return
    if isinstance(atom, int) and not isinstance(atom, bool):
        if not 0 <= atom <= _AT_MAX:
            raise ValueError(f"an int outside AT's range, 0 to {_AT_MAX}")
        return
    if isinstance(atom, (tuple, list)) and len(atom) == 2 and (
            all(isinstance(part, numbers.Integral)
                and 0 <= part <= _AT_HALF_MAX for part in atom)
            or all(isinstance(part, str) for part in atom)):
        return
    raise TypeError(f"a {type(atom).__name__} is not a tag, and AT holds tags")


#: PS3.5 Table 6.2-1: a Decimal String value is at most 16 characters.
_DS_MAX = 16


def _not_number_text(vr_words: str) -> ValueError:
    """The fit gates' refusal of a `str` that is not ASCII (#1217 (c)):
    the VR in words, never the value."""
    return ValueError(f"a str holding a character outside ASCII is not "
                      f"{vr_words} text")


def _ds_text_that_fits(value):
    """`value` with every caller's float or text spelled in 16 characters or fewer (#723, #898).

    pydicom writes a Python `float` with `repr`, so `0.1 + 0.2` set into a
    DS went out as `'0.30000000000000004'`, 19 characters; and it writes a
    `str` as the text given, so `'0.30000000000000004'` went out the same.
    Each value -- the atom, or each member of a list, or each
    backslash-separated part of a `str` -- is rewritten only when it is a
    `float` carrying no `original_string`, or a `str`, and its text (a
    `str`'s stripped, as pydicom writes it) is longer than 16 characters:

    - a whole number whose integer spelling fits is written that way, which
      is exact (`1234567890123456.0` -> `'1234567890123456'`);
    - anything else is rounded by pydicom's `format_number_as_ds`
      (`'0.30000000000000'`).

    A non-finite number has no DS spelling and raises, and so does a long
    `str` that names no number, and a `str` holding a character outside
    ASCII (#1217): its message names the VR, never the value.

    Args:
        value: The value about to be written under DS.

    Returns:
        Tuple: `(value, changes)`; `changes` lists `(set, written, exact)`
        per rewritten value, and is empty when nothing was rewritten, in
        which case `value` is returned unchanged.

    Raises:
        ValueError: A non-finite float, a long `str` that is not a finite
            number, or a `str` that is not ASCII. Raised inside `_merge`'s
            per-element `try`, so it becomes that element's `DATA_LOSS`
            row.
    """
    # `original_string` is the exemption that keeps every source value as
    # the file wrote it: pydicom keeps it on a DS it reads, #662's tagged
    # text keeps it across a reopen, and a source value over 16 characters
    # is the file's own statement, not ours to round. The length test alone
    # would rewrite it. Non-finite before the length test: `'nan'` and
    # `'inf'` fit, and neither is a DS value.
    #
    # A `str` is only ever a caller's (#898): a source DS is a `DSfloat`
    # carrying `original_string`, never a `str`, live and across a reopen,
    # and a configuration's valued REPLACE over 16 characters is refused at
    # load. Its exactness is judged on the decimal text, not on floats:
    # `'0.10000000000000001'` parses to the float 0.1, which is written
    # `'0.1'`; the floats are equal and the numbers are not, so a float
    # comparison would call the rewrite exact and say nothing.
    #
    # Not ASCII (#1217 (c), owner ruling 2026-11-30): the encode gate above
    # takes a character over U+00FF; one at or below it (`'1.5²'`, `'½'`)
    # reached pydicom, which lost the element in Python's words, quoting
    # the value ("could not convert string to float: '1.5²'"), or, for a
    # trailing NBSP, wrote the number without it. Not "not a number": an
    # ASCII non-number keeps its path. No `item!r` here, though the raises
    # below quote theirs: a set value may be an identifier.
    changes = []

    def fit(item, number, exact_against):
        whole = str(int(number)) if number.is_integer() else None
        if whole is not None and len(whole) <= _DS_MAX:
            changes.append((item, whole, exact_against(whole)))
            return whole
        # `format_number_as_ds` alone would write 1234567890123456.0 as
        # '1.2345678901e+15', which is why the integer spelling comes first.
        text = format_number_as_ds(number)
        changes.append((item, text, exact_against(text)))
        return text

    def one_text(item):
        if "\\" in item:
            return "\\".join(one_text(part) for part in item.split("\\"))
        text = item.strip()
        if len(text) <= _DS_MAX:
            return item
        number = float(text)
        if not isfinite(number):
            raise ValueError(f"{item!r} has no Decimal String spelling")
        return fit(item, number,
                   lambda written: Decimal(written) == Decimal(text))

    def one(item):
        if isinstance(item, str):
            if not item.isascii():
                raise _not_number_text("Decimal String")
            return one_text(item)
        if not isinstance(item, float) or getattr(item, "original_string", None):
            return item
        if not isfinite(item):
            raise ValueError(f"{item!r} has no Decimal String spelling")
        if len(str(item)) <= _DS_MAX:
            return item
        return fit(item, item, lambda written: float(written) == item)

    if isinstance(value, (list, tuple, MultiValue)):
        written = [one(item) for item in value]
    else:
        written = one(value)
    return (written if changes else value), changes


def _ds_fit_sentence(tag, within, changes) -> Tuple[bool, str]:
    """The note for `_ds_text_that_fits`' rewrite, and whether it was exact.

    Args:
        tag (str): The element's `gggg,eeee` tag.
        within (str): The enclosing sequence path, or "" at the top level.
        changes (list): `(set, written, exact)` per rewritten value.

    Returns:
        Tuple[bool, str]: True when every value is the same number it was,
        and the sentence. No path and no identifier: the parent prefixes
        the SOP Instance UID.
    """
    exact = all(ok for _set, _written, ok in changes)
    where = f"{within} > " if within else ""
    pairs = ", ".join(f"{set_!r} as '{written}'"
                      for set_, written, _ok in changes)
    # "a float" only when every value set was one: a caller's text (#898)
    # is "a value", so the sentence never calls a `str` a float.
    noun = ("a float" if all(isinstance(set_, float)
                             for set_, _written, _ok in changes)
            else "a value")
    if exact:
        # "integer spelling" only when every value written is one. For a
        # float an exact rewrite always is (repr is already the shortest
        # round-tripping spelling), but a caller's text can be exact and
        # fractional: '1.50000000000000000' is written '1.5' (#924 review).
        spelling = ("in its integer spelling, the same number"
                    if all(written.lstrip("-").isdigit()
                           for _set, written, _ok in changes)
                    else f"as the same number in {_DS_MAX} characters or "
                         f"fewer")
        return True, (
            f"Tag {where}{tag} (DS): {noun} longer than DS's {_DS_MAX} "
            f"characters was written {spelling}: {pairs}.")
    return False, (
        f"Tag {where}{tag} (DS): {noun} longer than DS's {_DS_MAX} "
        f"characters cannot be written exactly, and was rounded to fit: "
        f"{pairs}.")


#: PS3.5 Table 6.2-1 (2026d), IS: "The integer, n, represented shall be in
#: the range: -2^31 <= n <= (2^31-1)", in "12 bytes maximum".
_IS_MIN, _IS_MAX = -2 ** 31, 2 ** 31 - 1


def _is_value_that_fits(value):
    """`value` with every caller's number written as an integer in IS's range (#897).

    pydicom writes whatever number an IS is handed: `1e20` as 21 digits,
    `1.5` as `'1.5'`. Each value -- the atom, or each member of a list --
    is rewritten only when it is a real number (numpy's included), not a
    `bool` or a `str`, and carries no `original_string`:

    - a non-integer is rounded half-to-even (`1.5` -> `'2'`), and said;
    - the integer is then checked against IS's range, and a value outside
      it raises. So `2147483647.4` is written and `2147483647.6` is not.

    An integral value in range is written as pydicom wrote it (`7.0` ->
    `'7'`), with nothing said.

    Args:
        value: The value about to be written under IS.

    Returns:
        Tuple: `(value, changes)`; `changes` lists `(set, written)` per
        rounded value, and is empty when nothing was rounded.

    Raises:
        ValueError: A non-finite number, one outside IS's range after
            rounding, or a `str` that is not ASCII (#1217). Raised inside `_merge`'s per-element `try`, so it
            becomes that element's `DATA_LOSS` row: clamping would write a
            number with no relation to the one set.
    """
    # Numbers only, never an ASCII `str`: a range check on text set here
    # would change what a `set_attr` exports, and #920's range check on a
    # configuration's text is made at the configuration's doors since 2.1
    # (`config_manager._refused_number_text`). A `str` that is not ASCII is
    # refused (#1217 (c)), as `_ds_text_that_fits` refuses it, naming the
    # VR and never the value. `original_string` is #723's exemption:
    # a source IS is the file's statement, live and across a reopen.
    # `bool` is excluded to say that `True` is not a number set here; it is
    # equivalent today, since `True == 1` passes through unchanged, and no
    # test is written around it.
    changes = []

    def one(item):
        if isinstance(item, str) and not item.isascii():
            raise _not_number_text("Integer String")
        if (not isinstance(item, numbers.Real) or isinstance(item, (bool, str))
                or getattr(item, "original_string", None)):
            return item
        # An integer is always finite, and `isfinite` of one past a float's
        # range (`10**400`) raises OverflowError instead of the range words.
        if not isinstance(item, numbers.Integral) and not isfinite(item):
            raise ValueError(f"{item!r} has no Integer String spelling")
        # `int(...)` around `round` is for numpy 1.x, which `setup.py`
        # admits (`numpy>=1.26.0`): there `round()` of a numpy float is a
        # numpy float, whose text is `'2.0'`, a decimal in an IS. numpy 2
        # returns an `int`, so under it deleting `int(...)` changes nothing
        # and no test here can see it (an equivalent mutant on this venv).
        number = int(item) if item == int(item) else int(round(item))
        if not _IS_MIN <= number <= _IS_MAX:
            raise ValueError(
                f"{item!r} is outside IS's range, {_IS_MIN} to {_IS_MAX}")
        if number != item:
            changes.append((item, str(number)))
            return number
        return item

    if isinstance(value, (list, tuple, MultiValue)):
        written = [one(item) for item in value]
    else:
        written = one(value)
    return (written if changes else value), changes


def _is_fit_sentence(tag, within, changes) -> str:
    """The `WARNING` sentence for `_is_value_that_fits`' rounding.

    No path and no identifier: the parent prefixes the SOP Instance UID.
    """
    where = f"{within} > " if within else ""
    pairs = ", ".join(f"{set_!r} as '{written}'" for set_, written in changes)
    return (f"Tag {where}{tag} (IS): a number that is not an integer "
            f"cannot be written in an Integer String, and was rounded: "
            f"{pairs}.")


def _numeric_arm(vr, value):
    """The arm an ambiguous VR's `value` fits, or a refusal.

    For a VR not in `AMBIGUOUS_VR`, and for a bytes-like, empty or `None`
    value, returns `vr` unchanged, leaving pydicom's resolution. For
    integers, returns the `US`/`SS` arm that holds them when the VR has an
    `OW` arm (LUT Data and the retired Gray LUT Data), and `vr` unchanged
    for `US or SS`, which pydicom resolves from Pixel Representation.

    Args:
        vr (str): The element's dictionary VR string.
        value: The value about to be written.

    Returns:
        str: The VR to write under.

    Raises:
        ValueError: `value` is neither bytes nor numbers any arm fits.
            Raised inside `_merge`'s per-element `try`, so it becomes that
            element's `DATA_LOSS` row.
    """
    # One element two ways: numbers under `US`/`SS`, words under `OW`. An
    # explicit-VR source that wrote `US` hands back ints -- a list once
    # the store has held it -- and pydicom's write-time resolution would
    # still choose `OW` for them from the LUT Descriptor, whose writer
    # refuses anything but bytes, in `dcmwrite`, past `_merge`'s
    # per-element `try`: the whole file would fail.
    #
    # Keyed on the dictionary VR string, not on a tag: a tag-keyed branch
    # would be a second ambiguity table that drifts from pydicom's. All
    # four ambiguous strings reach the gate -- 34 tags and 4 repeater
    # patterns -- and only LUT Data (0028,3006) and the retired Gray LUT
    # Data (0028,1200) have both an `OW` arm and a numeric one.
    #
    # Any ambiguous VR is refused here ("this value fits no arm at all" is
    # one behaviour in one place); only the `OW` family is *chosen* here.
    # For `US or SS` the standard names a decider, so the header decides
    # and the value only vetoes, in the export-time pass with a `WARNING`
    # row rather than here from a partial dataset. "The value chooses the
    # VR" holds only where no header answers. `OB or OW` has no numeric
    # arm, so a number under it is refused.
    #
    # What fits no arm (numbers outside `US` and `SS`, floats, text) would
    # fail the whole file at `dcmwrite`, since pydicom's `OW` writer takes
    # only bytes. No ingest reaches the refusal -- an explicit source's
    # `US` is in range by construction -- only a caller's `set_attr`.
    #
    # `US` has a 2-byte explicit length, so 32767 entries at most under an
    # Explicit VR syntax. A longer list -- a caller's, or an Implicit VR
    # source's, where every length is 4 bytes -- does not raise: every
    # export states its VRs (#1107) and writes it `UN` with an INFO note
    # (`_relabel_long_short_length_values`, #692), which ingest decodes
    # back under its dictionary VR.
    arms = vr.split(" or ")
    if vr not in AMBIGUOUS_VR:
        return vr
    # Bytes are never numbers here: `list(b"\x00\x01")` is a list of
    # ints, so a bytes-like value is tested first. An empty or `None`
    # value writes a zero-length element under either arm.
    if value is None or isinstance(value, (bytes, bytearray, memoryview)):
        return vr
    values = list(value) if isinstance(value, (list, tuple, MultiValue)) \
        else [value]
    if not values:
        return vr
    if all(isinstance(x, numbers.Integral) for x in values):
        arm = _fitting_arm(arms, values)
        if arm is not None:
            # Only the `OW` family is decided here. `US or SS` keeps
            # pydicom's Pixel Representation answer, which is the better
            # one when the value fits it -- and when it does not, the
            # export-time pass refuses that answer rather than this one
            # guessing from a partial dataset.
            return arm if "OW" in arms else vr
    if "OW" in arms:
        raise ValueError(f"the value fits no numeric arm of {vr}, and OW "
                         f"holds only bytes")
    # One spelling for one behaviour: `US or SS` has no `OW` arm to
    # mention, and the rest of the sentence is the same refusal.
    raise ValueError(f"the value fits no numeric arm of {vr}")


def _outcome_of_a_task_not_done(marker, read_back_uid=None) -> "ExportOutcome":
    """The `ExportOutcome` for an instance the pool reports instead of a
    result (#673, #668): one that did not finish within the bound twice,
    one whose export ended a fresh worker alone, or one never run because
    no worker could start.

    Args:
        marker (_TaskNotDone): The pool's report; its `item` is the
            `ExportContext`.
        read_back_uid: As `_outcome_of_a_task_not_finished`.

    Returns:
        ExportOutcome: In the instance's plan position, keyed on its UID.
    """
    if isinstance(marker, _TaskDidNotFinish):
        return _outcome_of_a_task_not_finished(marker, read_back_uid)
    if isinstance(marker, _TaskEndedItsWorker):
        # A worker that died after its rename leaves the whole file, as a
        # stopped one does (owner ruling Q7 on X4: read back the same way).
        code = (f" (exit code {marker.exit_code})" if marker.exit_code
                else "")
        return _outcome_of_a_stopped_export(
            marker.item, read_back_uid,
            f"its export ended the worker process it ran on{code}, the "
            f"second time alone on a fresh worker process after a trivial "
            f"task had run on it")
    # `_TaskNotRun`: nothing ran, so nothing was written and nothing was
    # handed to a plugin. One row per instance, as #654 has one per file.
    ctx = marker.item
    return ExportOutcome(
        ok=False, output_path=getattr(ctx, "output_path", None),
        sop_instance_uid=getattr(getattr(ctx, "instance", None),
                                 "sop_instance_uid", None),
        error=("it was not written: no worker process could start, so its "
               "export was not run"),
        position=getattr(ctx, "position", None), handed=False)


def _outcome_of_a_task_not_finished(stopped,
                                    read_back_uid=None) -> "ExportOutcome":
    """The `ExportOutcome` for an instance whose export did not finish
    within the time bound twice (#673; owner ruling Q7).

    Failed, except where a file is at the planned path and `read_back_uid`
    reads the instance's own SOP Instance UID from it (owner ruling
    2026-11-23): the worker renames its file into place before it returns,
    so a worker stopped after the rename leaves the whole file. That
    instance counts as written, with one warning: what the stopped worker
    found while writing never reached the parent. A plugin's instance is
    never read back: there is no planned path to read.

    Args:
        stopped (_TaskDidNotFinish): The pool's report; its `item` is the
            `ExportContext`.
        read_back_uid (Optional[Callable[[str], Optional[str]]]): The
            reader of a file's `(0008,0018)`, None when it cannot be read.
            `session.export()` passes `session._sop_instance_uid_in`, the
            reader #1020's collision arm uses. None: no file is read
            back, and a file at the planned path is not counted.

    Returns:
        ExportOutcome: Either `ok=True` with the planned path and one
        warning, or `ok=False` with an `error` naming the bound and no
        path; its UID and plan position either way, and `handed` True for
        a plugin's instance.
    """
    return _outcome_of_a_stopped_export(
        stopped.item, read_back_uid,
        f"its export did not finish within the {stopped.bound:g} s bound "
        f"(ISOCENTER_TASK_TIMEOUT) twice, the second time alone on a fresh "
        f"worker process, and each worker it ran on was stopped")


def _outcome_of_a_stopped_export(ctx, read_back_uid,
                                 stopped_text) -> "ExportOutcome":
    """The outcome for an instance whose worker never answered, stopped at
    the bound or dead (#673, #668): the one read-back both share.

    Args:
        ctx (ExportContext): The instance's context.
        read_back_uid: As `_outcome_of_a_task_not_finished`.
        stopped_text (str): What happened, beginning "its export".

    Returns:
        ExportOutcome: Counted as written with a warning when the file at
        its planned path holds its UID; failed otherwise.
    """
    writer = getattr(ctx, "writer", None)
    refused = getattr(ctx, "refusal", None) is not None
    # A plugin's instance counts as handed (owner ruling Q-A on #783): the
    # worker was stopped, so whether `write()` was reached, and what it
    # kept of the dataset, cannot be read here. A `write()` that keeps the
    # token and then never returns (a stuck upload) holds it all the same,
    # and the recoverable-identity disclosure must count it. This also
    # counts an instance stopped before `write()` was reached: a disclosure
    # too many, never one too few. An instance refused before `write()`
    # raises at once and never reaches the bound.
    handed = writer is not None and not refused
    output_path = getattr(ctx, "output_path", None)
    uid = getattr(getattr(ctx, "instance", None), "sop_instance_uid", None)
    position = getattr(ctx, "position", None)
    if writer is not None:
        what = ("the exporter was handed its dataset, and what it wrote or "
                "kept of it is not known")
    elif output_path and os.path.exists(output_path):
        # A worker stopped after its rename leaves its file (review of
        # #673). The file is read back as `_report_export_collisions` reads
        # one (#1020), by the same reader, and decides (owner ruling
        # 2026-11-23). It is never deleted, whatever it holds.
        held = None if read_back_uid is None else read_back_uid(output_path)
        if read_back_uid is not None and isinstance(uid, str) and uid \
                and held == uid:
            # Counted, and still a `WARNING` row, for two facts read from
            # this module: the worker gathers its `DATA_LOSS` and
            # `WARNING` findings before the rename and returns them only
            # after it, so a stopped worker's findings about this file are
            # lost, and a file without its loss rows must not grade PASS;
            # and files are named by UID while an export into a folder an
            # earlier export used is allowed, so the file read back may be
            # that export's, written under another policy. No path: it is
            # `Subject_<Patient ID>/...`.
            return ExportOutcome(
                ok=True, output_path=output_path, sop_instance_uid=uid,
                warnings=[
                    f"I{stopped_text[1:]}. A file at its "
                    f"planned path holds its SOP Instance UID (0008,0018), "
                    f"so it is counted as written. What the stopped worker "
                    f"found while writing it (elements it dropped, claims "
                    f"of the source it could not honour) did not reach "
                    f"this process, and the file may be one an earlier "
                    f"export left under the same name."],
                position=position, handed=handed)
        if read_back_uid is None:
            what = ("a file is at its planned path, which a stopped worker "
                    "may have written; it is not counted as written")
        elif held is None:
            what = ("a file is at its planned path, and its SOP Instance "
                    "UID (0008,0018) could not be read back from it, so it "
                    "is not counted as written")
        else:
            # The UID read is not quoted: it is whatever the file holds.
            what = ("a file is at its planned path, and it holds another "
                    "SOP Instance UID (0008,0018), so it is not counted as "
                    "written")
    else:
        what = "no file is at its planned path"
    # Text, not the exception: `_report_export_failures` keeps a string as
    # given, and the class name would add nothing a reader needs. It names
    # no path (the output path is `Subject_<Patient ID>/...`).
    return ExportOutcome(
        ok=False, output_path=output_path, sop_instance_uid=uid,
        error=f"{stopped_text}; {what}", position=position, handed=handed)


def _in_plan_order(results) -> list:
    """`results` sorted by plan position, stably (#999).

    An `ExportOutcome` with a position comes first, by that position. Every
    other result (a bare exception from a lost worker, an outcome whose
    position is None) follows, in the order it arrived.

    Args:
        results (Iterable): What `run_parallel` returned for an export.

    Returns:
        list: The same results, reordered.
    """
    def key(item):
        position = getattr(item, "position", None) \
            if isinstance(item, ExportOutcome) else None
        return (1, 0) if position is None else (0, position)
    return sorted(results, key=key)


class DicomExporter:
    """
    Handles writing the Object Graph back to standard DICOM files.

    Provides static methods for saving Patients, Studies, or creating export batches from Validated/Curated data.
    """
    @staticmethod
    def _generate_export_contexts(
            patient: Patient,
            studies: List[Study],
            out_dir: str,
            compression: str = None,
            drop_foreign_icons: bool = False) -> List[ExportContext]:
        """
        Generates ExportContext objects for the given studies.

        Calculates output paths and metadata overrides for each instance in the
        provided studies.

        Args:
            patient (Patient): The patient object.
            studies (List[Study]): List of studies to export.
            out_dir (str): Output directory.
            compression (str, optional): Compression format (e.g. 'j2k').
            drop_foreign_icons (bool): Copied onto every context: the
                store-wide answer of `redaction_in_effect`, computed by
                the caller over every instance the export can see.

        Returns:
            List[ExportContext]: List of prepared export contexts.
        """
        # `drop_foreign_icons` is passed in rather than computed here
        # because it is a store-wide answer and this method sees one
        # patient: a per-patient computation would carry foreign icons for
        # the patients that happen not to have been redacted, the narrowing
        # `redaction_in_effect` documents as failing open. Each carrier's
        # own icon needs nothing from here: the worker reads the
        # attestation off the instance.
        contexts = []
        for st in studies:
            for se in st.series:
                for inst in se.instances:
                    # The session's stamps, from the one helper both
                    # doors call; see `export_stamp_attributes`.
                    pat_attrs, study_attrs, series_attrs = \
                        export_stamp_attributes(patient, st, se)

                    # Subject/Study/Series folders, via the naming every
                    # export format shares (`export_folder_names`).
                    subj_name, study_folder, series_folder = export_folder_names(
                        patient, st, se)

                    # The filename is the SOP Instance UID, as
                    # `DicomSession._export_dicom` names it, so both export
                    # paths write identical trees. InstanceNumber is not
                    # unique and collides silently within a series, so
                    # `0001.dcm` could be overwritten by a second instance
                    # claiming the same number. Do not introduce a
                    # "friendlier" name here without making it unique.
                    #
                    # Through the one helper both doors call, never
                    # formatted here: a UID that cannot name a file is
                    # refused there, and its context is still queued, so
                    # the instance fails as any other does and `write_tree`
                    # raises for it after writing the rest
                    # (GHSA-2rc2-r9r5-x7hm).
                    full_out_path, refusal = export_output_path(
                        os.path.join(out_dir, subj_name, study_folder,
                                     series_folder), inst)

                    # Resident pixels (a remediated or detached instance)
                    # travel on the context: the worker may have no other
                    # way to load them.
                    p_array = None
                    if inst.pixel_array is not None:
                        p_array = inst.pixel_array

                    # The sidecar location, so the worker reads the frame
                    # itself rather than receiving a copy.
                    sc_path, sc_offset, sc_length, sc_alg = None, None, None, None
                    if hasattr(inst, '_pixel_loader') and inst._pixel_loader:
                        # A type test, not a duck test: the block reads four
                        # attributes. Every `_pixel_loader` the package
                        # assigns is a `SidecarPixelLoader`; anything else
                        # (a test double, a bare callable) carries none of
                        # the four and is skipped.
                        pl = inst._pixel_loader
                        if isinstance(pl, SidecarPixelLoader):
                            sc_path = pl.sidecar_path
                            sc_offset = pl.offset
                            sc_length = pl.length
                            sc_alg = pl.alg

                    # Add to queue
                    ctx = ExportContext(
                        instance=inst,
                        output_path=full_out_path,
                        patient_attributes=pat_attrs,
                        study_attributes=study_attrs,
                        series_attributes=series_attrs,
                        pixel_array=p_array,
                        compression=compression,
                        sidecar_path=sc_path,
                        pixel_offset=sc_offset,
                        pixel_length=sc_length,
                        pixel_alg=sc_alg,
                        drop_foreign_icons=drop_foreign_icons,
                        source_modality=se.modality,
                        refusal=refusal,
                        # As `Session._build_export_plan` sets it (#999).
                        position=len(contexts),
                    )
                    contexts.append(ctx)
        return contexts

    @staticmethod
    def _report_export_losses(results, store_backend=None) -> int:
        """Log every loss the workers reported, and audit it if we can.

        Each loss is logged at WARNING always, and written as a
        `DATA_LOSS` audit row when `store_backend` is given. A loss on an
        instance whose write failed says the file itself was not written.

        Args:
            results (list): The workers' `ExportOutcome` objects, and any bare
                exception `run_parallel` returned for a lost worker.
            store_backend (SqliteStore, optional): Where the audit rows go.

        Returns:
            int: The number of losses reported.
        """
        # Warning and auditing are deliberately not the same condition.
        # The warning is unconditional because `write_tree` can never
        # supply a backend -- it is the serializer path, with no session
        # behind it -- and gating the report on one would make the fixture
        # generators in `scripts/` lose elements in total silence. The
        # audit entry is what turns a log line into a compliance record,
        # and needs a store.
        logger = get_logger()
        count = 0
        for r in results:
            # A worker can append a loss and *then* fail, so a loss does
            # not imply a file. The observation is still true -- the
            # element was dropped from the in-memory copy -- and
            # suppressing it would make the compliance record quietly
            # incomplete, so the row is kept and the statement corrected
            # instead: without the annotation, "was not exported" reads
            # as one element missing from a written file, next to the
            # `ERROR` row saying the file does not exist.
            failed = not getattr(r, "ok", False)
            for scope, loss in getattr(r, "losses", ()):  # Exceptions have none
                # Never `r.output_path`: it is `Subject_<Patient ID>/...`.
                # The row's key is `UNKNOWN`, as
                # `_report_export_failures` keys it.
                uid = r.sop_instance_uid or "UNKNOWN"
                if failed:
                    loss = (f"{loss} The file itself was not written: this "
                            "instance's export failed after the element was "
                            "dropped.")
                logger.warning(f"{r.sop_instance_uid or _NO_SOP_UID}: {loss}")
                count += 1
                if store_backend is not None:
                    # `log_audit`, not `log_audit_batch`: the batch method
                    # writes straight to the database while the audit
                    # writer thread is live, and swallows `sqlite3.Error`
                    # into a log line -- so contention would lose the very
                    # entry that exists because a log line was not enough.
                    # The queue is what `close()` drains.
                    store_backend.log_audit(
                        action_type="DATA_LOSS", entity_uid=uid, details=loss,
                        loss_scope=scope)
        return count

    @staticmethod
    def _report_export_corrections(results) -> int:
        """Log, at INFO, every descriptor a worker corrected on the way out.

        The parent's half of `ExportOutcome.corrections`, called beside
        `_report_export_losses` on both public write paths. No audit row
        is written. Only written files are reported.

        Args:
            results (list): The workers' `ExportOutcome` objects, and any bare
                exception `run_parallel` returned for a lost worker.

        Returns:
            int: The number of lines logged.
        """
        # In the parent because it is the process whose `isocenter` logger
        # has a handler; the worker is usually spawned, and a line it
        # logged would reach no one. This line is the only record (no
        # audit row), which is why where it is emitted matters. INFO, not
        # WARNING: the file is correct, nothing was lost, and the grade
        # must not move. A correction to a file that was never written
        # describes nothing, and the failure has its own ERROR row.
        logger = get_logger()
        count = 0
        for r in results:
            if not getattr(r, "ok", False):
                continue  # A lost worker or a failed write: no file.
            for note in r.corrections:
                # The instance, never `r.output_path`, which names the
                # Patient ID.
                logger.info("%s: %s", r.sop_instance_uid or _NO_SOP_UID,
                            note)
                count += 1
        return count

    @staticmethod
    def _report_export_warnings(results, store_backend=None) -> int:
        """Log and audit every claim a written file could not honour.

        The parent's half of `ExportOutcome.warnings`, called beside
        `_report_export_losses` and `_report_export_corrections` on both
        public write paths. Each warning is logged and, when
        `store_backend` is given, written as a `WARNING` audit row, which
        costs the run its `PASS` grade. Only written files are reported.

        Args:
            results (list): The workers' `ExportOutcome` objects, and any bare
                exception `run_parallel` returned for a lost worker.
            store_backend (SqliteStore, optional): Where the audit rows go.

        Returns:
            int: The number of warnings reported.
        """
        # In the parent for the reason all three reporters are: the worker
        # is usually a spawned process, with no store handle and an
        # `isocenter` logger that has no handler.
        #
        # `WARNING`, not a new action_type: the audit vocabulary is frozen
        # (13 words), and `WARNING` is the one that means "recorded, not
        # fatal": `get_audit_errors()` selects `ERROR` and `WARNING`, the
        # report renders both under "Exceptions & Errors", and a row there
        # costs the run its `PASS`. That grade movement is the point -- it
        # is what makes a preserved false label a reported fact rather
        # than a silent one. Not `DATA_LOSS`: nothing was dropped; the
        # label and the samples are both written exactly as the instance
        # held them (`import_files` draws the same line for a declined
        # duplicate).
        #
        # Only for written files: when the write failed there is no file
        # and the failure has its own `ERROR` row, and a lost worker
        # arrives as a bare exception with no `warnings` at all.
        logger = get_logger()
        count = 0
        for r in results:
            if not getattr(r, "ok", False):
                continue  # A lost worker or a failed write: no file.
            # Never `r.output_path`, which names the Patient ID: the key is
            # `UNKNOWN` when there is no UID, as
            # `_report_export_failures` keys it, and the line names the
            # instance in the worker's own words.
            uid = r.sop_instance_uid or "UNKNOWN"
            for warning in r.warnings:
                logger.warning("%s: %s", r.sop_instance_uid or _NO_SOP_UID,
                               warning)
                count += 1
                if store_backend is not None:
                    # `log_audit`, not `log_audit_batch` -- see the note
                    # in `_report_export_losses`.
                    store_backend.log_audit(
                        action_type="WARNING", entity_uid=uid,
                        details=warning)
        return count

    @staticmethod
    def _report_export_failures(results, store_backend=None):
        """Log every instance the workers could not write, and audit it.

        Each failure is logged at ERROR and, when `store_backend` is
        given, written as an `ERROR` audit row, which grades the export
        `REVIEW_REQUIRED`. The detail names the instance, never a path, is
        flattened to one line with its pipes escaped, and is not
        truncated.

        Args:
            results (list): The workers' `ExportOutcome` objects, and any bare
                exception `run_parallel` returned for a lost worker.
            store_backend (SqliteStore, optional): Where the audit rows go.

        Returns:
            List[Tuple[str, str]]: `(entity_uid, details)` per failure.
        """
        # The mirror of `_report_export_losses`, for the same reason: the
        # code that hits the exception is in a subprocess with no store
        # handle, so the failure travels back in the `ExportOutcome` and
        # is recorded here, in the parent.
        #
        # Flattened and pipe-escaped because the detail is rendered
        # straight into a markdown table row, and a validator error is a
        # repr'd list that arrives with both. Not truncated: a compliance
        # record that drops the end of the reason is its own small lie.
        logger = get_logger()
        failures = []
        for r in results:
            if isinstance(r, ExportOutcome):
                if r.ok:
                    continue
                # The row names the instance and never `r.output_path`,
                # in the key or the text: that path is
                # `<folder>/Subject_<Patient ID>/...`, and this row is
                # persisted, rendered into the compliance report and
                # carried by `ExportError.failures`. The exception can
                # repeat the path too -- an `OSError`'s `str()` appends
                # its filename -- which is why the reason goes through
                # `_export_failure_reason`, which spells an `OSError` by
                # its `strerror` and also cuts the traceback
                # pydicom's writer puts in its message: every frame of
                # one names a file by its absolute path (#1053). The same
                # shape as the WFDB row and the worker's console line. The caller
                # already holds the folder; the `EXPORT` row records it,
                # and nothing below it is the report's.
                uid = r.sop_instance_uid or "UNKNOWN"
                named = (f"instance {r.sop_instance_uid}" if r.sop_instance_uid
                         else _NO_SOP_UID)
                # `error` is the exception the worker caught, not prose,
                # so it is described here; `str()` of a message-less one
                # is `''` and the row would end in a colon. A string
                # is kept as given: no worker writes one, and prose
                # cannot be told apart from a path inside it.
                if isinstance(r.error, BaseException):
                    reason = _export_failure_reason(r.error)
                else:
                    reason = r.error if r.error is not None else "unknown error"
                detail = f"Export failed for {named}: {reason}"
            else:
                # `run_parallel` returns its own exception when a worker
                # dies before it can answer. There is no outcome to name
                # the instance with, and the row still has to exist.
                uid = "UNKNOWN"
                died = (_export_failure_reason(r)
                        if isinstance(r, BaseException) else r)
                detail = f"Export worker failed: {died}"

            # Each character that is not printable as its escape, as the
            # ingest row does (#1021, X8-Q4): a UID or a reason holding
            # ESC ran as an escape sequence in the terminal and reached
            # the report raw. **The key stays the UID as held**: it is
            # what the store and `ExportError.failures` name the
            # instance by. Only the console line's copy is escaped.
            detail = printable(" ".join(str(detail).split())).replace(
                "|", "\\|")
            logger.error("%s: %s", printable(str(uid)), detail)
            failures.append((uid, detail))
            if store_backend is not None:
                # `log_audit`, not `log_audit_batch` -- see the note in
                # `_report_export_losses`.
                store_backend.log_audit(action_type="ERROR", entity_uid=uid,
                                        details=detail)
        return failures

    @staticmethod
    def write_tree(
            patient: Patient,
            out_dir: str,
            studies: List[Study] = None,
            compression: str = None,
            show_progress: bool = True,
            executor=None,
            store_backend=None):
        """Write an object graph to disk as DICOM, exactly as it stands.

        **This applies no de-identification.** It is the serializer, not
        the pipeline: it runs no PHI scan, honours no subset filter,
        and applies no redaction zones. Whatever is in `patient` is what
        lands on disk. It writes no de-identification markers, and keeps a
        source's Longitudinal Temporal Information Modified `(0028,0303)`
        as the graph holds it: a source `UNMODIFIED` is written beside a
        date the store shifted (#1040, owner ruling Q1 A).

        `DicomSession.export()` is the pipeline, and is what a caller
        de-identifying a cohort wants. It performs the same write, after
        the burned-in identifier scan (`check_burned_in`), the subset
        filter, the recoverable-identity disclosure (`check_reversibility`)
        and the configured redaction rules.

        Use it to write a graph built by hand, with no session behind it,
        as `scripts/generate_test_dataset.py` and the other fixture
        generators do. Files land in the same `Subject/Study/Series` tree
        as `session.export()` writes (`export_folder_names`), named by SOP
        Instance UID. Elements that could not be written are logged, and
        audited when `store_backend` is given.

        Two instances written to one file are not reported here, whether
        they share a UID or their file names differ only in a way the
        volume ignores (letter case on a case-insensitive volume): the
        later write replaces the earlier and the call returns.
        `session.export()` writes an `ERROR` row for both cases.

        Args:
            patient (Patient): The patient root object.
            out_dir (str): Destination directory.
            studies (List[Study], optional): Write only these studies.
                Defaults to every study under `patient`.
            compression (str, optional): `'j2k'` for JPEG 2000 Lossless, or
                None for Explicit VR Little Endian. Nothing else.
            show_progress (bool): If True, shows a progress bar.
            executor (ProcessPoolExecutor, optional): Shared executor for
                parallelism. It is held to `ISOCENTER_TASK_TIMEOUT` too: at
                the first wait past the bound every one of its worker
                processes is killed, and the executor cannot be used again.
            store_backend (SqliteStore, optional): Where to write a
                `DATA_LOSS` audit entry for each element that could not be
                written, and an `ERROR` audit row for each instance that
                could not be written. Callers of this path usually have no
                session and so pass nothing; both are logged either way.

        Raises:
            ValueError: If `compression` is neither None nor `'j2k'`,
                before anything is written.
            RuntimeError: If any instance failed to write, after every
                other instance is written. The message names the count and
                the first error. On worker processes an instance whose
                write runs past `ISOCENTER_TASK_TIMEOUT` (600 s by
                default) twice, the second time alone, is one failure. On
                a caller's executor the first wait past the bound stops
                the call, and every instance whose result had not come
                back is counted, even one whose file was written: nothing
                is read back. On threads (a free-threaded build, or
                `ISOCENTER_FORCE_THREADS`) nothing is bounded.
        """
        # First, so an empty tree refuses too: the value is wrong whether
        # or not there is anything to write with it.
        _compresses(compression)
        if studies is None:
            studies = patient.studies
        if not os.path.exists(out_dir):
            os.makedirs(out_dir)
        logger = get_logger()

        # The foreign-icon gate is computed here, once, over the whole tree
        # about to be written -- not inside `_generate_export_contexts`,
        # which sees one patient at a time. Attestation only: there
        # is no session and so no configuration to consult; this is the
        # serializer, and the configuration half of the condition is
        # structurally unavailable to it. The attestation half is not, and
        # applies -- dropping an icon out of a graph that carries a
        # redaction attestation is a property of carrying icon bytes at
        # all, not one of the pipeline gates `write_tree` deliberately
        # skips. Each carrier's own icon needs nothing extra here: the
        # worker reads the attestation off that instance, and the
        # contexts carry no zones on this path.
        drop_foreign = redaction_in_effect(_instances_in(patient, studies))
        export_tasks = DicomExporter._generate_export_contexts(
            patient, studies, out_dir, compression,
            drop_foreign_icons=drop_foreign)

        if not export_tasks:
            logger.warning("No instances found to export.")
            return

        # #1079, owner ruling Q10 of 2026-11-25: an instance holding a
        # `memoryview` is handed to the worker as a copy holding the
        # `bytes` it views; the others as they are.
        export_tasks = [_with_views_as_bytes(task) for task in export_tasks]

        if show_progress:
            logger.info(f"Starting parallel export of {len(export_tasks)} instances...")

        # Mode D, as `export_batch()` runs under `session.export()`
        # (#1210, owner ruling Q1): the time bound, and each task
        # isolated so a worker that dies or runs past the bound costs its
        # instance alone. `chunksize=1` because the bound times one task;
        # a chunk of ten would put ten instances under one wait.
        #
        # **No `maxtasksperchild`, ever.** It outranks
        # `ISOCENTER_FORCE_THREADS` in `run_parallel`'s dispatch, and the
        # fixture generators and tests that patch
        # `_export_instance_worker` in this process rely on the variable
        # keeping the work here. `isolate` alone reaches the recycling
        # pool on processes and changes nothing on threads, where the
        # bound changes nothing either: a thread cannot be stopped, so on
        # a free-threaded build and under the variable this call is still
        # unbounded (Q3). Not `isolate` with a caller's executor, which is
        # not ours to isolate (`run_parallel` refuses the pair); that
        # executor is still bounded, and its workers are killed at the
        # first wait past the bound (Q7).
        results = run_parallel(
            _export_instance_worker,
            export_tasks,
            desc="Exporting",
            chunksize=1,
            show_progress=show_progress,
            executor=executor,
            # An ExportOutcome per task -- or an exception, if
            # `run_parallel` itself lost a worker or stopped the pool at
            # the bound. Without the flag that raises out of the
            # iteration and discards every result queued behind it.
            yield_exceptions=True,
            task_timeout=resolve_task_timeout(),
            isolate=executor is None)
        # As in `export_batch()`: a task the pool reports instead of a
        # result becomes an outcome naming its instance, in its place in
        # the plan, so the count, the row and the raise name the instance
        # and never the pool's marker class. No read-back (Q6): this path
        # has no session and so no reader; a file at the planned path is
        # not counted as written.
        results = _in_plan_order(
            _outcome_of_a_task_not_done(r, None)
            if isinstance(r, _TaskNotDone) else r
            for r in results)
        # The pool's stop at the bound on a caller's executor (Q7) comes
        # back as one bare exception after the results that arrived, and
        # names no instance. Each planned instance with no result behind
        # it becomes a failed outcome of its own in its place, so there is
        # one row per instance (Q2) and no row or raise spells the pool's
        # class name. On an ordered `map` the results queued behind the
        # one waited on are lost with the workers, so a file may be at its
        # planned path: it is not read back (Q6) and is counted failed.
        bound = next((r for r in results if isinstance(r, _RanPastTheBound)),
                     None)
        if bound is not None:
            answered = {r.position for r in results
                        if isinstance(r, ExportOutcome)}
            results = _in_plan_order(
                [r for r in results if r is not bound]
                + [ExportOutcome(
                    ok=False, output_path=getattr(ctx, "output_path", None),
                    sop_instance_uid=getattr(getattr(ctx, "instance", None),
                                             "sop_instance_uid", None),
                    error=("the pool was stopped before its result came "
                           f"back: {bound}; a file at its planned path is not "
                           "read back"),
                    position=ctx.position)
                   for ctx in export_tasks if ctx.position not in answered])
        DicomExporter._report_export_losses(results, store_backend)
        DicomExporter._report_export_warnings(results, store_backend)
        DicomExporter._report_export_corrections(results)
        # One `ERROR` row per instance not written when a store is handed
        # in (Q2), as `export_batch()` writes them; logged either way.
        failures = DicomExporter._report_export_failures(results,
                                                         store_backend)
        success_count = sum(1 for r in results
                            if isinstance(r, ExportOutcome) and r.ok)
        failed = len(failures)

        logger.info(f"Export Complete. Success: {success_count}/{len(export_tasks)}")

        if failed:
            # The serializer has no summary to return: any failure raises,
            # naming the count and the first error, after every other
            # instance is written. The error is spelled from the result,
            # never from the row's detail: an exception as the export's
            # `ERROR` row spells it (#1077, one spelling per behaviour,
            # #1053): its class, its message cut at a traceback, an
            # `OSError` by its `strerror` and never its path, which is
            # `Subject_<Patient ID>/...`. An error that is already prose
            # (an instance stopped by `ISOCENTER_TASK_TIMEOUT`) is quoted
            # as it stands. When the pool was stopped at the bound (Q7) and
            # the first error is another, the stop is said after it, by its
            # `str()`, never its class name. Through `printable`, as the
            # row is (#1021, owner ruling 2026-11-30).
            errors = [r.error if isinstance(r, ExportOutcome) else r
                      for r in results
                      if isinstance(r, BaseException) or (
                          isinstance(r, ExportOutcome) and not r.ok)]
            first = errors[0]
            spelled = (_export_failure_reason(first)
                       if isinstance(first, BaseException) else str(first))
            if bound is not None and str(bound) not in spelled:
                spelled = f"{spelled}. {bound}"
            raise RuntimeError(
                f"Export incomplete. {failed} failed. "
                f"First error: {printable(spelled)}")

    @staticmethod
    def export_batch(
            export_tasks: Iterable[ExportContext],
            show_progress: bool = True,
            total: int = None,
            executor=None,
            maxtasksperchild: int = None,
            disable_gc: bool = False,
            store_backend=None,
            read_back_uid=None):
        """
        Exports a flat list of ExportContexts using parallel workers.

        Args:
            export_tasks (Iterable[ExportContext]): Iterator/List of tasks.
            show_progress (bool): If True, shows progress bar.
            total (int, optional): Total count for progress bar.
            executor (optional): Shared executor.
            maxtasksperchild (int, optional): Worker recycle rate (for memory management).
            disable_gc (bool): If True, disables GC in workers for throughput.
            store_backend (SqliteStore, optional): Where to write a
                `DATA_LOSS` audit entry for each element the workers could
                not write. Without it the losses are still logged, but
                only logged.
            read_back_uid (Callable[[str], Optional[str]], optional): The
                reader of a file's SOP Instance UID, for an instance whose
                worker was stopped at the time bound with a file at its
                planned path (#673): a file holding the instance's UID
                counts as written. None: such a file is not counted.

        Returns:
            ExportSummary: what reached disk and what did not. An
            instance that was written but lost an element counts as
            written; the loss is reported separately.
        """
        logger = get_logger()
        # No early return for an empty batch: `export_tasks` may be an
        # iterator, and testing it would consume it.

        if show_progress:
            count_str = str(total) if total else "?"
            logger.info(f"Starting global parallel export of {count_str} instances...")

        results = run_parallel(
            _export_instance_worker,
            export_tasks,
            desc="Exporting",
            chunksize=1,
            show_progress=show_progress,
            total=total,
            executor=executor,
            maxtasksperchild=maxtasksperchild,
            disable_gc=disable_gc,
            # Same reason as `write_tree`: `_report_export_failures`'
            # Exception arm is unreachable without it, and a lost worker
            # would take the whole batch's accounting with it.
            yield_exceptions=True,
            # Read here, once per export (#673). It reaches the recycling
            # pool `session.export()` always asks for, and `write_tree()`
            # passes it too (#1210). On threads (a free-threaded build,
            # `ISOCENTER_FORCE_THREADS`) neither call can stop a task.
            task_timeout=resolve_task_timeout(),
            # A worker that dies costs its instance alone (#668): the rest
            # are written, and the one that ends a fresh worker alone is
            # named. Not with a caller's executor, which is not ours to
            # isolate (tests hand one in).
            isolate=executor is None)
        # An instance the pool reports instead of a result (not written in
        # time twice, ended its worker alone, or never run) comes back as a
        # `_TaskNotDone` holding its context: an outcome naming it, in its
        # place in the plan, so its row is keyed on its UID and not
        # UNKNOWN.
        results = (_outcome_of_a_task_not_done(r, read_back_uid)
                   if isinstance(r, _TaskNotDone) else r
                   for r in results)

        # Then into plan order (#999), here, in the parent, and never by
        # asking the pool for order: on the ordered path the results held
        # behind a dead worker's index are lost (#887). Everything below
        # walks this list, so one sort orders the audit rows, `failures`,
        # `written_uids` and `ExportError`'s `First:` alike. Stable, so
        # what has no position (a bare exception from a lost worker, or a
        # context built by hand) keeps its arrival order after the rest.
        # By position, never by UID: an instance whose UID is `''` or
        # None fails keyed UNKNOWN and still has its place.
        results = _in_plan_order(results)
        DicomExporter._report_export_losses(results, store_backend)
        DicomExporter._report_export_warnings(results, store_backend)
        DicomExporter._report_export_corrections(results)
        # No raise here: the failures are audited rather than raised, and
        # the summary is what lets the caller say how many of the
        # requested instances exist.
        failures = DicomExporter._report_export_failures(results, store_backend)
        summary = ExportSummary(
            # An `ok` outcome always carries its UID: `export_file_name`
            # refuses an instance whose UID is empty or not a `str`
            # before anything is written (GHSA-2rc2-r9r5-x7hm), so a
            # UID-less instance fails and is in `failures`, keyed UNKNOWN
            # like its ERROR row. Behind that, the write puts the UID into
            # Media Storage SOP Instance UID and `save_as(...,
            # enforce_file_format=True)` refuses an empty one (#613).
            # Never fall back to `output_path` here: it is
            # `Subject_<Patient ID>/...`, and this repr is printed and
            # logged.
            #
            # An `ok` outcome with no path is a plugin's `write()` that
            # wrote nothing for its instance (#783): not written, and not
            # a failure. The DICOM worker always names a path.
            written_uids=[r.sop_instance_uid
                          for r in results
                          if isinstance(r, ExportOutcome) and r.ok
                          and r.output_path is not None],
            failures=failures,
            _paths_by_position={
                r.position: r.output_path for r in results
                if isinstance(r, ExportOutcome) and r.ok
                and r.output_path is not None and r.position is not None},
            _skipped=[r.sop_instance_uid for r in results
                      if isinstance(r, ExportOutcome) and r.ok
                      and r.output_path is None],
            _handed=[r.sop_instance_uid for r in results
                     if isinstance(r, ExportOutcome) and r.handed],
            # Parallel to `failures`: `_report_export_failures` appends one
            # entry per result that is not an `ok` outcome, in this order.
            _failure_positions=[
                r.position if isinstance(r, ExportOutcome) else None
                for r in results
                if not (isinstance(r, ExportOutcome) and r.ok)])

        logger.info(f"Export Complete. Success: {summary.written}/{total or '?'}")
        return summary

    @staticmethod
    def _finalize_dataset(ds, compression=None, pixel_array=None):
        """
        Finalizes the dataset before saving.

        Applies compression if requested and validates the IOD against DICOM standards.

        Args:
            ds (pydicom.Dataset): The dataset to process.
            compression (str, optional): 'j2k' or None.
            pixel_array (np.ndarray, optional): Pixel data to compress.

        Returns:
            pydicom.Dataset: The finalized dataset.

        Raises:
            ValueError: If validation fails.
        """
        # `_compresses`, the one predicate: anything but None or `"j2k"`
        # raises rather than writing natively in silence.
        if _compresses(compression):
            _compress_j2k(ds, pixel_array)

        errs = IODValidator.validate(ds)
        if errs:
            # Raised, not returned: the export worker's `except` is what
            # turns a failure into an `ExportOutcome` with an ERROR row.
            raise ValueError(f"Validation Errors: {errs}")

        return ds

    @staticmethod
    def _create_ds(inst):
        """Helper to create a fresh FileDataset from an Instance."""
        meta = FileMetaDataset()
        # The attribute when the `sop_class_uid` property is empty.
        sop_class = inst.sop_class_uid
        if not sop_class and "0008,0016" in inst.attributes:
            sop_class = inst.attributes["0008,0016"]

        meta.MediaStorageSOPClassUID = sop_class
        meta.MediaStorageSOPInstanceUID = inst.sop_instance_uid
        # Explicit VR Little Endian, never Implicit (#1107). `_merge` has
        # already chosen each element's VR -- a private element's recorded
        # one when its value still fits -- and only an Explicit VR syntax
        # puts that choice on the wire. Under Implicit VR a reader takes a
        # private VR from its own dictionary, and where the device wrote
        # another (GE `GEMS_PETD_01` (0009,109D): `SS` stored, `SL` listed)
        # pydicom raises `BytesLengthException` on the whole file. Every
        # file not compressed keeps this syntax: a pixel-less, float or
        # 32-/64-bit file under `use_compression=True` too (owner ruling
        # Q1, 2026-10-14). Not to be confused with
        # `reversibility.PAYLOAD_TRANSFER_SYNTAX`, the Implicit VR UID
        # *value* of (0400,0510), which names the token's payload and
        # stays as it is (#790).
        #
        # Encoding comes from meta.TransferSyntaxUID below; see the
        # note on the JPEG 2000 branch in `_compress_j2k`.
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
        return ds

    @staticmethod
    def _merge_stamp(ds, attrs):
        """Stamp an owner's attributes over the instance's own copies.

        `_merge`, for the three owner mappings of
        `export_stamp_attributes`, with one difference: a stamp that
        cannot be written fails the file.

        Args:
            ds (pydicom.Dataset): The dataset, after the instance's merge.
            attrs (dict): One owner's `{"gggg,eeee": value}`.

        Raises:
            ValueError: Naming the tag and the reason its `DATA_LOSS`
                row would have carried; it adds no value of its own.
        """
        # Owner rulings on #1009 (2026-10-08, 2026-10-09). A stamp
        # `_merge` refuses leaves `ds` holding what the instance's merge
        # put there: the element is not lost, the OWNER'S value is, and
        # the file goes out carrying the instance's copy -- the source's
        # Patient ID, or the value a pass wrote -- under a row saying the
        # tag was not exported. A Patient's Name did that all along (PN
        # raises at `add_new`), and so did a Study or Series Instance UID
        # of `bytes`.
        #
        # - **One rule for every stamp, copy or no copy.** It does not
        #   ask whether `ds` holds the tag. A graph built by hand holds
        #   no instance copy of Patient ID, and `Patient(7, ...)` there
        #   failed the file until the text gate made a number under LO
        #   one element's loss (#939); asked `Tag in ds`, this let that
        #   file out with no Patient ID at all (delta review, finding 1).
        #   So a value neither level can write fails the file too, where
        #   it was one deduped row.
        # - **A `ValueError` out of the worker**, so the instance fails
        #   as any other does: an ERROR row, an `ExportError`, no file.
        # - **Not for a stamp that is written**: `study.study_date = 7`
        #   is stamped as the text `7`, as it was.
        refused = []
        DicomExporter._merge(ds, attrs, refused)
        for _scope, detail in refused:
            tag = detail[len("Tag "):len("Tag gggg,eeee")]
            reason = detail.split("(data loss): ", 1)[-1]
            raise ValueError(
                f"the owner's value for {tag} cannot be written "
                f"({reason}); the file is not written")

    @staticmethod
    def _take_copies_a_stamp_replaces(losses, start, *stamps):
        """Take out every row for the instance's own copies of tags an
        owner stamps.

        Args:
            losses (list): The worker's `(scope, detail)` rows, edited in
                place. Called straight after the instance's own top-level
                merge, so `losses[start:]` is that merge's rows.
            start (int): Where that merge began appending.
            *stamps (dict): The owner mappings `_merge_stamp` will write.
        """
        # #1029, owner ruling Q4 of 2026-11-25. The file carries the
        # owner's stamp, never the instance's copy: `export_stamp_attributes`
        # maps all five stamped tags, and `_merge_stamp` either writes the
        # owner's value or fails the file. So a row saying the copy was
        # "not exported" is never true of a file that is written.
        #
        # - **Every row, whatever its reason.** Until X6 only the rows the
        #   text gate added (#939, #1028, #1014) were taken out; those
        #   pydicom wrote at `add_new` (a number under PN or UI, `bytes`
        #   that do not decode under DA or UI) stayed, beside a file
        #   holding the owner's value. Measured: 15 of 25 cells, live and
        #   reopened. They were STANDARD, so no grade moves.
        # - **Taken out before the sequences are merged.** A nested
        #   item's Patient ID is no owner's to stamp. Since #1078 its row
        #   names the sequence (`Tag (0088,0200) > 0010,0020 not
        #   exported`), so the prefix below never matches it; the order
        #   is kept so the instance's rows are the only ones looked at.
        # - **Matched on the row's own prefix**, the one `_merge` writes.
        stamped = tuple(f"Tag {tag} not exported" for attrs in stamps
                        for tag in attrs)
        losses[start:] = [row for row in losses[start:]
                          if not row[1].startswith(stamped)]

    @staticmethod
    def _merge(ds, attrs, losses=None, vrs=None, *, revrs=None, within="",
               corrections=None, warnings=None, encoded_elsewhere=()):
        """Merges a dictionary of attributes into a pydicom Dataset.

        Keys that are not `gggg,eeee` (the `_`-prefixed bookkeeping keys)
        and group 0000 are skipped. An element that cannot be written is
        not written, and is reported rather than raised.

        Args:
            ds (pydicom.Dataset): The dataset to add to, in place.
            attrs (dict): `{"gggg,eeee": value}`.
            losses (list, optional): Collects `(scope, detail)` for every
                element that could not be written; the scope
                (`loss_scope_for_tag`) is what grades the run. With None,
                the loss is logged here instead.
            vrs (dict, optional): The `{tag: vr}` map an item carries for
                its private tags (`DicomItem.attribute_vrs`). The
                patient/study/series merges pass nothing: those are
                standard tags whose VRs the dictionary knows.
            revrs (list, optional): Collects one `_ReVr` per private
                element written under a VR other than the one recorded for
                it, or collapsed from several values to one. With None, a
                collapse is logged here instead.
            within (str): The sequence an item's element sits in, for the
                re-VR sentence.
            corrections (list, optional): Collects the INFO note for a
                float set into a DS that was written in its integer
                spelling (#723). With None, it is logged here instead.
            warnings (list, optional): Collects the WARNING sentence for a
                float set into a DS that was rounded to fit (#723). With
                None, it is logged here instead. The three owner-stamp
                merges pass neither.
            encoded_elsewhere (Collection[str]): Tags that
                `_refuse_text_the_file_cannot_encode` does not judge here,
                because the worker writes or refuses them on its own
                terms. The instance's top-level merge only: the two SOP
                UIDs, which the file meta repeats, and a label over
                pixels, which `_write_pixel_geometry` writes again.
        """
        # `losses` and `revrs` are accumulators rather than return values
        # because `_merge` is called five times per instance and once per
        # sequence item, and the loss or change belongs to the instance:
        # the worker turns `revrs` into one `WARNING` sentence
        # (`_re_vr_warning`), which a sentence per call would not be.
        #
        # `vrs` is parallel rather than attached to the values:
        # `attributes` holds what the element *is*, and pairing every value
        # with a VR would change that shape for every reader of it.
        for t, v in attrs.items():
            # Explicit VRs for the legacy `gantry` encrypted-identity tags.
            # Nothing writes them now (identities go in (0400,0500)); this
            # is the read-back path for a store from the one release that
            # did. They are private, so `dictionary_VR` below raises for
            # them and they would fall to the private-tag fallback instead
            # of their own VRs. This pairs with the WHITELIST_TAGS
            # exemption in `privacy.py`: remove one without the other and
            # the sweep strips what this preserves.
            if t == "0099,0010":
                ds.add_new(0x00990010, 'LO', v)
                continue
            if t == "0099,1001":
                ds.add_new(0x00991001, 'OB', v)
                continue

            # The Encrypted Attributes item's two elements take their VR
            # from the value's type, not only the dictionary: (0400,0510)
            # is the transfer syntax UID (UI), (0400,0520) the Encrypted
            # Content (OB), and a `str` is written UI and bytes OB. The
            # type rule exists because a graph can still hold an item in
            # the pre-1.0 layout, with the token under (0400,0510), which
            # the export passes through as the graph holds it (the
            # session writes a WARNING row for it). One of our tokens is
            # written as OB bytes -- even where an Implicit VR read
            # handed it back as a `str` -- never as a 248-character UI.
            if t in ("0400,0510", "0400,0520") and isinstance(
                    v, (str, bytes, bytearray)):
                if ReversibilityService.is_one_of_ours(v):
                    vr, v = 'OB', v.encode("utf-8") if isinstance(v, str) else v
                else:
                    vr = 'UI' if isinstance(v, str) else 'OB'
                ds.add_new(Tag(int(t[:4], 16), int(t[5:], 16)), vr, v)
                continue

            if t.startswith("_") or "," not in t:
                continue

            g, e = map(lambda x: int(x, 16), t.split(','))

            # Skip Command Set elements (Group 0000) which are illegal for file persistence
            if g == 0x0000:
                continue

            # The value as the Python value it equals, once, in front of
            # every reader below (#938). It rebinds the local and never
            # writes `attrs`: under threads that is the live graph, and
            # the edit would be one no revision recorded. The identity
            # arms above `continue` before this; they take `str` and
            # bytes only.
            given, v = v, _export_value(v)
            vr, encoded, re_vr, standard = None, None, None, False
            try:
                vr = dictionary_VR(Tag(g, e))
                standard = True
                if vr == 'AT':
                    v = _one_tag(given, v)
            except Exception:
                # Not a standard tag. Almost always a private (odd-group)
                # one, kept because the caller set `remove_private_tags=
                # False`; logging instead of writing here would leave it
                # in the graph and the index but not in the file.
                #
                # The source element's own VR first, when one was
                # recorded at ingest and the value STILL CONFORMS TO IT.
                # The conformance test is the whole design: a recorded
                # VR is a fact about the value the source file carried,
                # and anonymisation, redaction or a plain `set_attr` can
                # replace that value with one the VR no longer fits.
                # Deferring to it unconditionally would put a backslash
                # or an over-long value through a VR that mangles it.
                # When it does not fit, the fallback encoder decides.
                recorded = (vrs or {}).get(t)
                if recorded == 'AT':
                    # The standard arm's rule (#1201): a pair naming one
                    # tag is that tag, and any other tuple is the list it
                    # equals. The tag goes to the gate below as its `int`,
                    # which `_value_fits_vr` admits under AT, never as the
                    # tuple, which it refuses (the old LO text and re-VR
                    # row). A `str` pair pydicom cannot read stays a tuple
                    # and takes the fallback, as it did.
                    one = _one_tag_of(given)
                    v = _one_tag(given, v) if one is None else one
                if v is None or (isinstance(v, (list, tuple, MultiValue))
                                 and len(v) == 0):
                    # A zero-length element: the source asserted the
                    # tag's presence and gave it no value, and DICOM has
                    # an encoding for exactly that. Dropping it would be
                    # a different claim about the source, as inventing a
                    # value would. The recorded VR is the source's own
                    # answer; `UN` is what an element whose VR was never
                    # known is (PS3.5 6.2.2), which is every private
                    # element of an Implicit VR source, because
                    # `_record_private_vr` refuses to record `UN`.
                    #
                    # An empty container is the same assertion as `None`
                    # -- present, no value; PS3.5 7.4 makes no
                    # distinction on the wire. It must be caught here:
                    # `_value_fits_vr([], vr)` is False under every VR
                    # (it recurses over the elements, and an empty list
                    # has none), so `[]` would fall through to the
                    # fallback and export as `LO` whatever the source
                    # recorded. The value is normalised to `None` because
                    # pydicom's empty spellings are not interchangeable:
                    # `add_new(tag, 'DS', ())` raises `TypeError` and `PN`
                    # raises `AttributeError`, while `None` writes a
                    # zero-length element under every VR.
                    #
                    # Handled HERE and not by widening `_value_fits_vr`.
                    # That function recurses over a list, so admitting
                    # `None` would make `[None, 'B']` "fit" LO --
                    # `add_new` accepts it and `filewriter` then raises
                    # `TypeError: sequence item 0: expected a bytes-like
                    # object, NoneType found` past `_merge`'s try, failing
                    # the whole file rather than the element.
                    vr = recorded if recorded is not None else 'UN'
                    v = None
                elif recorded is not None and _value_fits_vr(v, recorded):
                    vr = recorded
                else:
                    encoded = DicomExporter._fallback_encoding(v)

            try:
                # An ambiguous VR with an `OW` arm, holding numbers: the
                # value decides the arm, not pydicom. pydicom picks `OW`
                # from a sibling descriptor and then writes a list of ints
                # as bytes, which raises in `dcmwrite` and fails the file.
                # A value no arm fits raises here instead, and becomes
                # this element's loss row below.
                # Here, inside the loss arm's `try`, and not beside
                # `dictionary_VR` above: that `except` is the private-tag
                # fallback, and a standard tag routed through it would be
                # re-encoded silently instead of reported.
                if vr is not None:
                    vr = _numeric_arm(vr, v)
                # A value its standard VR cannot hold is this element's
                # DATA_LOSS row (#939, #986, #1000, #1018, #1026): pydicom
                # would take it here and fail the whole file at
                # `dcmwrite`, or write a value that is not the one held.
                # A file's own IS or DS under a text VR is its text first
                # (#1017). On the dictionary's arm only (`standard`): a
                # private tag's value is written by the fallback encoder,
                # and a recorded private VR was already asked by
                # `_value_fits_vr`.
                if standard:
                    v = _file_text_under_a_text_vr(vr, v)
                    _refuse_what_the_vr_cannot_hold(vr, v)
                # Text the file cannot encode (#1063, #1078), under the
                # dictionary's VR or a private element's recorded one
                # (owner ruling Q8: the element is lost under a PRIVATE
                # row, never written under LO, which writes `?` for it in
                # most files). Here, inside the per-element `try`: the
                # recorded VR is chosen in the `except` above, where a
                # raise would fail the file. Not for the fallback
                # encoder's VR (`encoded`), which is LO, UT or UN.
                if encoded is None and t not in encoded_elsewhere:
                    _refuse_text_the_file_cannot_encode(vr, v)
                elif encoded is None and t == "0028,0004":
                    # The top-level label is the worker's to judge, once
                    # it knows whether pixels are written: no element and
                    # no row here. A row here would sit beside a file
                    # `_write_pixel_geometry` writes with a label, or
                    # beside one never written (a failed file keeps its
                    # loss rows), and `add_new` would have spelled
                    # undecodable bytes in CPython's words.
                    try:
                        _refuse_text_the_file_cannot_encode(vr, v)
                    except ValueError:
                        continue
                # A caller's float in a standard DS, spelled to fit its 16
                # characters (#723). Here, inside the loss arm's `try`, so
                # a non-finite float is this element's DATA_LOSS row; and
                # on the standard arm only (`encoded` is None): a private
                # tag's float goes through the fallback encoder's own VR
                # choice. The note is gathered rather than written now,
                # because `add_new` can still refuse the element.
                ds_note = None
                if vr == "DS" and encoded is None:
                    v, changes = _ds_text_that_fits(v)
                    if changes:
                        ds_note = _ds_fit_sentence(t, within, changes)
                # Its IS sibling (#897): a caller's number rounded to an
                # integer (a WARNING row), or outside IS's range and raised
                # here, so it is this element's DATA_LOSS row.
                if vr == "IS" and encoded is None:
                    v, changes = _is_value_that_fits(v)
                    if changes:
                        ds_note = (False, _is_fit_sentence(t, within, changes))
                if vr is None:
                    if encoded is None:
                        raise ValueError(
                            f"no VR fits a {type(v).__name__} value")
                    # The one shape change in the fallback: a
                    # multi-valued element with an over-long value
                    # collapses to a single `UT` join. That is not a
                    # DATA_LOSS row, because the values are all present
                    # and recoverable, but VM n -> 1 must not be
                    # discovered by reading the file, so it is said where
                    # the tag is still a tag: onto `revrs` for the
                    # instance's one sentence, or to the log when there is
                    # nowhere to put it. The backslash-bearing case never
                    # reaches this: the encoder returns None for it before
                    # the collapse.
                    collapsed = (encoded[0] == 'UT'
                                 and isinstance(v, (list, tuple, MultiValue))
                                 and len(v) > 1)
                    if collapsed and revrs is None:
                        get_logger().warning(
                            "Tag %s written as a single UT value: one of "
                            "its %d values exceeds LO's 64-character cap, "
                            "so the multiplicity collapses from %d to 1. "
                            "The values are backslash-joined and "
                            "recoverable by splitting.", t, len(v), len(v))
                    # A VR other than the recorded one, or a collapse:
                    # what re-ingest of an explicit-VR file records
                    # changes, so it is reported under any syntax.
                    # Kept until `add_new` has accepted the element; a
                    # refusal there is a loss, not a re-VR.
                    if collapsed or (recorded is not None
                                     and encoded[0] != recorded):
                        re_vr = _ReVr(tag=t, within=within,
                                      recorded=recorded, written=encoded[0],
                                      values=len(v) if collapsed else None)
                    vr, v = encoded
                if vr == "CS":
                    # Built with validation off (#603): a Code String is
                    # written as the source held it (owner ruling of
                    # 2026-10-10, kept by Q6 on #603), and `add_new` ran
                    # pydicom's check under `reading_validation_mode` (its
                    # `DataElement` default; `writing_validation_mode` is
                    # never read on this path), whose
                    # `UserWarning` for `ct` or `m` reached the terminal from
                    # a worker process and the caller's stream from
                    # `write_tree()` under threads, for a value nothing
                    # changes. Not `catch_warnings`: it edits process-wide
                    # filters and `_merge` runs on threads. CS only, so
                    # every other VR's warning still speaks.
                    ds.add(pydicom.DataElement(
                        Tag(g, e), vr, v,
                        validation_mode=pydicom.config.IGNORE))
                else:
                    ds.add_new(Tag(g, e), vr, v)
                if re_vr is not None and revrs is not None:
                    revrs.append(re_vr)
                if ds_note is not None:
                    # Exact: an INFO note, no row. Rounded: a WARNING row
                    # naming both spellings (owner ruling Q3).
                    exact, sentence = ds_note
                    sink = corrections if exact else warnings
                    if sink is not None:
                        sink.append(sentence)
                    elif exact:
                        get_logger().info(sentence)
                    else:
                        get_logger().warning(sentence)
            except Exception as exc:
                # Say "not exported": this is an element the caller asked
                # for that will not be in the output, not an internal
                # hiccup.
                #
                # Reported by handing it back rather than logging it
                # here: `_merge` runs inside `_export_instance_worker`,
                # which may be in a subprocess with no store handle and
                # no logger the caller can see. The parent logs it and
                # writes the audit entry.
                # Inside an item the row names the sequence path, in the
                # spelling of the DS and IS fit rows (`_ds_fit_sentence`),
                # outermost first (#1078). Path only, no item index (owner
                # ruling Q5 of 2026-11-25): two items of one sequence
                # losing one tag for one reason are one row after the
                # dedupe below, and an item's row is never the instance's.
                named = f"{within} > {t}" if within else t
                loss = (f"Tag {named} not exported (data loss): "
                        f"{describe_exception(exc)}")
                if losses is None:
                    get_logger().warning(loss)
                    continue
                # The scope is attached here, where `t` is still a tag,
                # not in the parent where it is only a substring of a
                # sentence.
                #
                # The dedupe is needed because the merges overlap by tag
                # -- (0010,0010), (0008,0020), (0020,000d), (0020,000e)
                # are all in `inst.attributes` *and* in the
                # patient/study/series mapping stamped over it -- and the
                # message is deterministic, so one malformed value present
                # at two levels lands here twice and section 3 of the
                # compliance report would double-count it. Keys within a
                # single `attrs` are unique, so the duplicate can only
                # come from a second call.
                entry = (loss_scope_for_tag(t), loss)
                if entry not in losses:
                    losses.append(entry)

    # PS3.5 6.2: `LO` is a Long String, 64 characters maximum.
    _LO_MAX = 64

    @staticmethod
    def _fallback_encoding(value) -> Optional[Tuple[str, Any]]:
        """How to write a tag the standard dictionary does not know.

        Bytes are written `UN`; numbers and text as `LO`, or `UT` when the
        text exceeds 64 characters or contains a backslash (so it
        round-trips as one value, with literal backslashes); a list,
        tuple or `MultiValue` goes to `_fallback_multivalue`.

        Args:
            value (Any): The value about to be written.

        Returns:
            Optional[Tuple[str, Any]]: `(vr, value)`, the VR and the value
            encoded for it; None when nothing fits, which the caller
            reports as data loss.
        """
        # Picking the VR and encoding the value are one decision, not two,
        # because pydicom accepts almost anything at `add_new` and only
        # raises when the dataset is written: a wrong pairing here fails
        # the whole export, thousands of instances later, with a
        # `TypeError` from `filewriter`, not the offending element.
        #
        # PS3.5 6.2.2 ("Unknown (UN) Value Representation") makes `UN` the
        # VR for an unknown value -- not A.1, which is the Implicit VR
        # Little Endian Transfer Syntax and says nothing about it -- and
        # for raw bytes that is right. It is wrong for everything else:
        # `UN` is an OB-family VR and rejects `str` at write time. The same
        # section's second clause -- a known VR whose value exceeds what a
        # 16-bit length field can carry is relabelled `UN` -- is the rule
        # behind `BINARY_RETENTION_MAX_BYTES`, so this and that threshold
        # rest on one paragraph of the standard.
        #
        # Numbers are stringified, which is what the EAV table
        # (`instance_attributes.value_text`) does to them anyway; otherwise
        # whether a private tag exported would depend on whether a save had
        # happened yet.
        #
        # `UT` has a value multiplicity of 1, where `LO` is 1-n, so a
        # backslash-delimited value past 64 characters round-trips as one
        # string. Widening `LO` to cover it would be worse: an over-long
        # `LO` is non-conformant.
        #
        # A multi-valued value is not only an EAV artefact: `populate_attrs`
        # stores whatever pydicom produced, a `MultiValue` for VM > 1 on
        # the in-memory path `session.export()` takes, and a reload hands
        # back a `list`. Both must reach `_fallback_multivalue`.
        if isinstance(value, (bytes, bytearray)):
            return 'UN', bytes(value)
        if isinstance(value, memoryview):
            return 'UN', value.tobytes()
        if isinstance(value, bool):
            # Returns what the `int` arm below would, so deleting it
            # changes nothing that a test can see. It is a guard: `bool`
            # is an `int` subclass, and if the numeric arm ever emits a
            # numeric VR, a `bool` falling through to it is written as
            # `1`. Ordering this arm above `int` is the mechanism.
            return 'LO', str(value)
        if isinstance(value, (int, float)):
            return 'LO', str(value)
        if isinstance(value, str):
            # `\` is the value delimiter of every 1-n VR (PS3.5 6.2).
            # Under `LO`, pydicom writes it as a separator and re-splits
            # on it at read time, so a value that legitimately contains
            # one -- a source `LT`/`ST`/`UT` element, where backslash is
            # ordinary text -- would come back as two values, silently, from
            # conformant input. `UT` is VM 1: no separating in
            # either direction, and the value round-trips byte-faithfully.
            fits_lo = (len(value) <= DicomExporter._LO_MAX
                       and '\\' not in value)
            return ('LO' if fits_lo else 'UT'), value
        # Last, because `str`, `bytes` and `bytearray` are sequences too
        # and each has its own answer above.
        if isinstance(value, (list, tuple, MultiValue)):
            return DicomExporter._fallback_multivalue(value)
        return None

    @staticmethod
    def _fallback_multivalue(values) -> Optional[Tuple[str, Any]]:
        """The same decision for a value with more than one value.

        Each value is encoded by `_fallback_encoding`'s scalar rules and
        the element is written as a multi-valued `LO`, so an in-memory
        `MultiValue` and the list of strings a reload hands back export to
        the identical element. No VR is restored and no type is inferred.
        The 64-character cap is checked per value; when any one value
        exceeds it the element is one `UT` string, the values joined with
        backslashes. An empty sequence is a zero-length `UN` element.

        Args:
            values (Sequence): A `list`, `tuple` or `MultiValue`.

        Returns:
            Optional[Tuple[str, Any]]: `(vr, value)`; None, which the
            caller reports as data loss of the whole element, when any
            value has no text encoding (an `object`, `bytes`, a nested
            list that does not collapse to one string) or contains a
            backslash.
        """
        # Two shapes arrive here and both must work. In memory pydicom
        # hands back a `MultiValue`, which is a `MutableSequence` and *not*
        # a `list` subclass -- `isinstance(value, list)` misses it, the
        # same trap `save_vertical_attributes` documents on the storage
        # side. After a save/close/reopen, `load_vertical_attributes`
        # reassembles the EAV rows as a plain list of strings. The two
        # converge because the EAV stores `str(atom)`, and each atom here
        # is encoded by the same scalar rules that produced that string.
        #
        # Strings, not a restored numeric VR: `[1, 2, 3]` is not worked
        # back to `US`, and a multi-valued `AT` stringifies to
        # `(0010,0010)` per value exactly as the VM = 1 case does, rather
        # than being forked into a second answer. A recorded private VR is
        # `_value_fits_vr`'s question, not this function's.
        #
        # PS3.5 6.2 bounds each *value* of a multi-valued element, so two
        # 50-character values under `LO` are conformant even though their
        # encoding is 101 bytes. When one value exceeds 64 no text VR holds
        # both the length and the multiplicity -- `LO` is 1-n and capped,
        # `UT` is unbounded and VM 1 -- hence the `UT` join.
        #
        # One value with no text encoding loses the whole element,
        # siblings included: there is no half-written element in DICOM,
        # and two of three vendor values written silently is a disguised
        # loss, not a smaller one.
        atoms = []
        for atom in values:
            encoded = DicomExporter._fallback_encoding(atom)
            if encoded is None:
                return None
            text = encoded[1]
            # `bytes` (from the `UN` arm) and `list` (from a nested
            # sequence) both land here and neither can be a value of a
            # multi-valued text element.
            if not isinstance(text, str):
                return None
            atoms.append(text)

        if not atoms:
            # `_merge` never reaches this with an empty container: it
            # decides before calling (the recorded VR, or `UN`). This is
            # the answer a *direct* caller gets, and it is PS3.5 6.2.2's
            # -- a zero-length element whose VR was never known is `UN`,
            # not `LO`. `None` rather than `[]` because `None` is the one
            # empty spelling `add_new` accepts under every VR. Without
            # this arm the join below returns `('LO', [])` for an empty
            # list (`all(...)` over nothing is True), which disagrees
            # with `_merge`.
            return 'UN', None

        # An atom containing `\` cannot be a value of any 1-n VR: the
        # backslash *is* the multiplicity on the wire (PS3.5 6.2), so a
        # reader cannot tell the atom's content from the element's
        # arity -- `LO` re-splits it and the VM inflates, silently.
        # Joining to `UT` is ambiguous in the same way, so the whole
        # element is reported as data loss instead: a loud loss beats a
        # silently wrong element. This check must run BEFORE the
        # over-long collapse below -- once collapsed to `UT`, the join
        # and the atom's own backslash are indistinguishable and the
        # value is unrecoverable, so the combination of an over-long
        # sibling and a backslash-bearing atom takes this arm, not the
        # join.
        if any('\\' in atom for atom in atoms):
            return None

        # A new list every time, never the input: `_merge` rebinds the
        # value it is handed, and the mapping it read belongs to the live
        # object graph.
        if all(len(atom) <= DicomExporter._LO_MAX for atom in atoms):
            return 'LO', atoms
        return 'UT', '\\'.join(atoms)

    @staticmethod
    def _merge_sequences(ds, sequences: Dict[str, Any], losses=None, *,
                         revrs=None, within="", corrections=None,
                         warnings=None, withheld=None):
        """Write the graph's sequences into `ds`, recursing into each item.

        Args:
            ds (pydicom.Dataset): The dataset to modify.
            sequences (Dict[str, DicomSequence]): Dictionary mapping tags to Sequence objects.
            losses (list, optional): `_merge`'s loss accumulator.
            revrs (list, optional): `_merge`'s re-VR accumulator,
                threaded to every item so a nested element joins its
                instance's one sentence.
            within (str): The enclosing sequence path, for that sentence.
            corrections (list, optional): Appended to with
                `_label_as_written`'s note for every item whose
                (0028,0004) was respelled, prefixed with the item, and
                handed to every item's `_merge` for its #723 notes.
            warnings (list, optional): Handed to every item's `_merge`
                for its #723 WARNING sentences.
            withheld (dict, optional): Collects `{id(item): reason}` for
                every Icon Image Sequence item whose declared (0028,0004)
                could not be written, with the reason its loss row would
                have carried. That row is not appended, and the item's
                label notes are not either: the worker withholds the item
                (`_write_back_nested_pixels`) under one row of its own.
        """
        for tag_str, dicom_seq in sequences.items():
            g, e = map(lambda x: int(x, 16), tag_str.split(','))
            tag = Tag(g, e)

            pydicom_seq = Sequence()
            for index, item in enumerate(dicom_seq.items):
                # No encoding flags on the item: pydicom writes a sequence
                # item with the enclosing file's encoding.
                ds_item = Dataset()

                path = (f"{within} > ({tag_str})" if within
                        else f"({tag_str})")
                # The (0028,0004) respelling, per item and before its
                # `_merge`: pydicom warns as the raw value is assigned, so
                # respelling afterwards would be too late. A copy, never
                # `item.attributes` -- under threads that is the live graph.
                attributes, respelled = _label_as_written(item.attributes)
                fell_back = _label_fallback_warning(item.attributes)
                # An icon's rows are gathered apart first, so a label the
                # merge could not write can be told from them (Q6).
                icon = tag_str == ICON_IMAGE_SEQUENCE and withheld is not None
                own = [] if icon else losses
                DicomExporter._merge(ds_item, attributes, own,
                                     vrs=getattr(item, 'attribute_vrs', None),
                                     revrs=revrs, within=path,
                                     corrections=corrections,
                                     warnings=warnings)
                reason = (_label_not_written(attributes, ds_item, own)
                          if icon else None)
                if reason is not None:
                    # Owner ruling Q6 (2026-11-25): an icon item whose
                    # label could not be written is withheld whole, under
                    # one row naming it, as #1082 withholds an icon whose
                    # pixels were not ingested. Its pixels without a label
                    # describe no image (PS3.3 C.7.6.1.1.6). The label's
                    # own row and notes would speak of an item the file
                    # does not hold, so they are not kept.
                    withheld[id(ds_item)] = reason
                else:
                    if respelled is not None and corrections is not None:
                        corrections.append(
                            f"{path} item {index}: {respelled}")
                    if fell_back is not None and warnings is not None:
                        warnings.append(f"{path} item {index}: {fell_back}")
                if icon:
                    for entry in own:
                        if entry not in losses:
                            losses.append(entry)
                DicomExporter._merge_sequences(ds_item, item.sequences, losses,
                                               revrs=revrs, within=path,
                                               corrections=corrections,
                                               warnings=warnings,
                                               withheld=withheld)

                pydicom_seq.append(ds_item)

            ds.add_new(tag, 'SQ', pydicom_seq)
