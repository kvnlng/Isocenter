"""The export worker reads the graph; it must never write it (#184).

`_export_instance_worker` used to end its dataset assembly with
`populate_attrs(ds, inst)` -- the *ingest* reader, pointed at the
dataset the worker had just built and writing what it found back onto
the live instance. `add_sequence_item` appends, so every sequence item
came back as a duplicate (1 -> 2 -> 3 across exports), and every
patient/study/series tag stamped onto the dataset landed in
`inst.attributes` through `set_attr`. Both writes bump `_revision`, so
the next `save()` persisted the duplicates and a reload had them for
real.

Latent through `session.export()` -- `maxtasksperchild=25` pins the
workers to subprocesses on every interpreter, so only a pickled copy
was mutated (that pinning is #185, filed separately) -- but real
through the public `DicomExporter.export_batch()`/`write_tree()`, whose
`maxtasksperchild` defaults to None: on a free-threaded build the
worker runs on the parent's own objects. Measured on 3.14.7t before
the fix: `write_tree()` on a graph with one `(0008,1140)` item left
two.

What the call actually contributed was measured before it was deleted
(#184): the exported file is byte-identical with and without it, for a
hand-built pixel instance with a sequence, an ingested CT with a
sequence and a private tag, and an ingested ECG waveform. Its one live
effect was indirect -- the worker's two later
`inst.attributes.get("0008,0060")` reads saw the *merged* modality via
the writeback -- and those reads asked the assembled dataset
directly, which carried the same merged view without touching the
graph. Since #869 no Modality is stamped from the series, and the guard
judges by `ExportContext.source_modality`, the source's; the modality
test below pins that on both sides.
"""
import os

import numpy as np
import pydicom
import pytest

from isocenter.entities import DicomItem, Instance
from isocenter.io_handlers import ExportContext, _export_instance_worker

SC = "1.2.840.10008.5.1.4.1.1.7"
SR = "1.2.840.10008.5.1.4.1.1.88.11"


def _pixel_instance():
    inst = Instance("1.2.3.4.500", SC, 1)
    inst.attributes.update({
        "0008,0060": "OT",
        "0028,0010": 4, "0028,0011": 4,
        "0028,0100": 8, "0028,0101": 8, "0028,0102": 7,
        "0028,0002": 1, "0028,0004": "MONOCHROME2", "0028,0103": 0,
    })
    inst.set_pixel_data(np.arange(16, dtype=np.uint8).reshape(4, 4))
    item = DicomItem()
    item.set_attr("0008,0100", "12345")
    item.set_attr("0008,0104", "a code meaning")
    inst.add_sequence_item("0040,a730", item)
    return inst


def _ctx(inst, out, source_modality="CT"):
    # The shape both doors build since #869: no Modality and no Series
    # Number in the series stamp, and the source's Modality on its own
    # field for the missing-pixel guard.
    return ExportContext(
        instance=inst,
        output_path=out,
        patient_attributes={"0010,0010": "DOE^J", "0010,0020": "P1"},
        study_attributes={"0020,000d": "1.2.3"},
        series_attributes={"0020,000e": "1.2.4"},
        compression=None,
        source_modality=source_modality)


def test_an_in_process_export_leaves_the_graph_exactly_as_it_found_it(
        tmp_path):
    """The threads-style pin: worker on the live object, nothing moves.

    Called in-process deliberately -- this is what
    `export_batch()`/`write_tree()` do under threads (3.14t's default
    path), where `ctx.instance` *is* the caller's object. Everything the
    old writeback touched is asserted: the sequence item count, the
    attribute dict, and `_revision` -- the last one because it is what
    decides whether the next `save()` persists a mutation the caller
    never made.
    """
    inst = _pixel_instance()
    attrs_before = dict(inst.attributes)
    revision_before = inst._revision
    items_before = len(inst.sequences["0040,a730"].items)

    outcome = _export_instance_worker(
        _ctx(inst, str(tmp_path / "one.dcm")))
    assert outcome.ok, outcome.error

    assert len(inst.sequences["0040,a730"].items) == items_before, (
        "the worker appended a duplicate sequence item to the live graph")
    assert inst.attributes == attrs_before, (
        "the worker wrote merged patient/study/series tags back onto "
        "the instance")
    assert inst._revision == revision_before, (
        "the worker dirtied the instance, so the next save() would "
        "persist an edit the caller never made")


def test_a_plugin_writer_leaves_the_graph_exactly_as_it_found_it(tmp_path):
    """The same pin through a plugin's path (#783): the worker builds the
    dataset from the live instance and hands it to `write()`, which may do
    anything with it. Nothing reaches the graph."""
    import json

    from support.plugin_exporters import Recorder

    inst = _pixel_instance()
    attrs_before = dict(inst.attributes)
    revision_before = inst._revision
    items_before = len(inst.sequences["0040,a730"].items)

    ctx = _ctx(inst, str(tmp_path / "unused.dcm"))
    ctx.writer = Recorder
    ctx.writer_options = {}
    ctx.export_folder = str(tmp_path / "out")
    ctx.folder_names = ("Subject_P1", "Study_1", "Series_1")
    ctx.exported_patient_id = "P1"
    outcome = _export_instance_worker(ctx)
    assert outcome.ok, outcome.error
    with open(outcome.output_path, encoding="utf-8") as handle:
        assert json.load(handle)["item_uid"] == "1.2.3.4.500"

    assert len(inst.sequences["0040,a730"].items) == items_before
    assert inst.attributes == attrs_before
    assert inst._revision == revision_before


def test_a_mutating_plugin_writer_leaves_the_graph_exactly_as_it_found_it(
        tmp_path):
    """#1200: the plugin above only reads what it is handed. This one edits
    the dataset in place everywhere it can (`plugin_exporters.Mutating`),
    and the graph is compared with a deep copy taken before: a dataset that
    shared a list, an item or an array with the graph would carry the edit
    back. Called in process, so `ctx.instance` is the caller's object, as
    under threads."""
    import copy

    from support.plugin_exporters import Mutating

    inst = _pixel_instance()
    inst.set_attr("0008,0008", ["ORIGINAL", "PRIMARY"])
    attrs_before = copy.deepcopy(inst.attributes)
    items = inst.sequences["0040,a730"].items
    item_attrs_before = [copy.deepcopy(item.attributes) for item in items]
    items_before = len(items)
    pixels_before = inst.get_pixel_data().tobytes()
    revision_before = inst._revision

    ctx = _ctx(inst, str(tmp_path / "unused.dcm"))
    ctx.writer = Mutating
    ctx.writer_options = {}
    ctx.export_folder = str(tmp_path / "out")
    ctx.folder_names = ("Subject_P1", "Study_1", "Series_1")
    ctx.exported_patient_id = "P1"
    outcome = _export_instance_worker(ctx)
    assert outcome.ok, outcome.error

    assert inst.attributes == attrs_before
    assert inst.attributes["0008,0008"] == ["ORIGINAL", "PRIMARY"]
    items = inst.sequences["0040,a730"].items
    assert len(items) == items_before
    assert [item.attributes for item in items] == item_attrs_before
    assert inst.get_pixel_data().tobytes() == pixels_before
    assert inst._revision == revision_before


def test_repeated_exports_write_byte_identical_files(tmp_path):
    """The accumulation, pinned at the artefact: 1 -> 1 -> 1, not 1 -> 2 -> 3.

    Before the fix each pass appended what the previous pass left, so
    the *third* file carried three copies of the sequence item while the
    first carried one. Byte-comparing successive outputs is the
    strongest available spelling of "the exported file is unchanged".
    """
    inst = _pixel_instance()
    digests = []
    for n in range(3):
        out = str(tmp_path / f"pass_{n}.dcm")
        outcome = _export_instance_worker(_ctx(inst, out))
        assert outcome.ok, outcome.error
        with open(out, "rb") as fh:
            digests.append(fh.read())

    assert digests[0] == digests[1] == digests[2], (
        "successive exports of one instance produced different files")
    exported = pydicom.dcmread(str(tmp_path / "pass_2.dcm"))
    assert len(exported[0x0040A730].value) == 1


def test_the_missing_pixel_check_judges_by_the_source_modality(tmp_path):
    """The worker's "Pixels missing for Image Modality" refusal judges by
    the source's Modality (`ExportContext.source_modality`), never by the
    one the file will carry, which a configuration's rule sets (#869,
    review of #873). Both directions:

    - source CT, no pixels anywhere, and the instance's own Modality
      emptied by a rule: refused, naming CT;
    - source SR, no pixels: written, because SR legitimately has none.
      Judged as "OT", the default for a file with no Modality, it would be
      refused.
    """
    ct_inst = Instance("1.2.3.4.501", SC, 1)
    ct_inst.set_attr("0008,0060", "")
    outcome = _export_instance_worker(
        _ctx(ct_inst, str(tmp_path / "ct.dcm"), source_modality="CT"))
    assert outcome.ok is False
    assert "Pixels missing for Image Modality CT" in str(outcome.error)
    assert not os.path.exists(str(tmp_path / "ct.dcm"))

    sr_inst = Instance("1.2.3.4.502", SR, 1)
    outcome = _export_instance_worker(
        _ctx(sr_inst, str(tmp_path / "sr.dcm"), source_modality="SR"))
    assert outcome.ok, outcome.error
    assert os.path.exists(str(tmp_path / "sr.dcm"))
    # And the judged value did not come to rest on the graph.
    assert "0008,0060" not in sr_inst.attributes


def test_a_context_with_no_source_judges_an_empty_modality_as_an_image(
        tmp_path):
    """A context built by hand, with no `source_modality`, falls back to the
    written Modality, and an empty one reads as `OT`: an empty Modality
    says nothing about what the instance is, so it must not wave a
    pixel-less file through as non-image (review of #873, delta nit).
    Kills: the fallback reading `''` as a modality."""
    inst = Instance("1.2.3.4.503", SC, 1)
    inst.set_attr("0008,0060", "")
    outcome = _export_instance_worker(
        _ctx(inst, str(tmp_path / "empty.dcm"), source_modality=None))
    assert outcome.ok is False
    assert "Pixels missing for Image Modality OT" in str(outcome.error)
