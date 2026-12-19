"""A lossless JPEG with restart intervals, or a point transform, is read exactly.

With no JPEG Lossless plugin for pydicom, which is a default install, `.57`
and `.70` are decoded by `imagecodecs.ljpeg_decode`. Measured through
ingest, export and report (3.12.14, pydicom 3.0.2), on two 12-bit `.70` files:

* **imagecodecs 2026.8.16** returns other samples for a stream with restart
  intervals (T.81 DRI) and for one with a point transform (the scan header's
  `Al`) of 1. The export held those samples, no row was written, and the
  report graded `PASS`.
* **imagecodecs 2026.11.11** returns the samples encoded. Its release notes
  list both fixes.

Nothing in this library can see the difference, so the remedy is the
`install_requires` floor, `imagecodecs>=2026.11.11`, and these tests are red
under 2026.8.16. The runners install the newest release, so the tests alone
would not notice the floor being lowered: the last one reads it.

Names `isocenter.imagecodecs_handler`, `isocenter.io_handlers` and
`isocenter.session`.
"""
import ast
import os
import sqlite3
from pathlib import Path

import imagecodecs
import numpy as np
import pydicom
import pytest

from isocenter.session import DicomSession
from support.decode_doors import (LJPEG, LJPEG_SV1, dataset,  # noqa: F401
                                  pydicom_answer, pydicom_cannot, write)
from support.lossless_jpeg import lossless_jpeg

_YY, _XX = np.mgrid[0:16, 0:16]
#: 12-bit samples, every one even, so a point transform of 1 loses nothing.
SAMPLES = (_XX * 200 + _YY * 10).astype(np.uint16)

SHAPES = {
    "plain": {},
    "restart-every-row": {"restart_rows": 1},
    "restart-every-5-rows": {"restart_rows": 5},
    "point-transform-1": {"point_transform": 1},
    "both": {"restart_rows": 1, "point_transform": 1},
}


@pytest.mark.parametrize("shape", SHAPES.values(), ids=SHAPES)
@pytest.mark.parametrize("ts", [LJPEG, LJPEG_SV1], ids=[".57", ".70"])
def test_the_exported_pixels_are_the_ones_encoded(
        tmp_path, pydicom_cannot, ts, shape):
    stream = lossless_jpeg(SAMPLES, 12, **shape)
    # The stream is what the test says it is: libjpeg-turbo, which is not
    # the decoder the library uses here, reads the same samples from it.
    assert imagecodecs.jpeg_decode(stream).tolist() == SAMPLES.tolist()

    path = write(tmp_path, dataset(ts, [stream], rows=16, cols=16,
                                   bits_allocated=16, bits_stored=12))
    db, out = str(tmp_path / "s.db"), tmp_path / "out"
    report = tmp_path / "r.md"
    with DicomSession(persistence_file=db) as session:
        summary = session.ingest(os.path.dirname(path))
        assert not summary.failures, summary.failures
        session.export(str(out), format="dicom")
        session.generate_report(str(report))
    # pydicom is not asked for a point transform (#1267), so only the other
    # shapes reach the fixture's refusal.
    assert pydicom_cannot["ingests"]
    assert bool(pydicom_cannot["n"]) is ("point_transform" not in shape)

    (written,) = out.rglob("*.dcm")
    assert pydicom.dcmread(written).BitsStored == 12
    # pydicom's own decode of the export, which the fixture does not reach.
    exported, _label = pydicom_answer(written)
    assert exported.dtype == np.uint16
    assert exported.tolist() == SAMPLES.tolist()
    with sqlite3.connect(db) as conn:
        assert not conn.execute(
            "SELECT details FROM audit_log WHERE action_type IN "
            "('WARNING', 'DATA_LOSS', 'ERROR')").fetchall()
    (grade,) = [line for line in report.read_text(encoding="utf-8").splitlines()
                if "Validation Status" in line]
    assert "PASS" in grade


def test_the_declared_floor_is_a_release_that_reads_them():
    """`setup.py` admits no imagecodecs below 2026.11.11."""
    tree = ast.parse((Path(__file__).parents[1] / "setup.py").read_text(
        encoding="utf-8"))
    (declared,) = [node.value for node in ast.walk(tree)
                   if isinstance(node, ast.Constant)
                   and isinstance(node.value, str)
                   and node.value.startswith("imagecodecs")]
    assert declared.startswith("imagecodecs>=")
    floor = tuple(int(part) for part in declared.split(">=")[1].split("."))
    assert floor >= (2026, 11, 11)
