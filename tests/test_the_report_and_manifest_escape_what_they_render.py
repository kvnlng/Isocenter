r"""The report and the HTML manifest escape the values they render (#1021).

`report.md` wrote every table cell raw. The writers already flatten and
pipe-escape a row's `details`, but no one did that to the entity column:
a SOP Instance UID `1.2.3|4` under a `DATA_LOSS` row added a column to
section 3.1, and one holding a newline split the row over two lines. No
cell escaped HTML or control characters either, so a refused export of a
UID `<script>alert(1)</script>` put raw HTML into section 4, and an ESC
went to the terminal that printed the file.

Now every data value in every table goes through `reporting._cell`:
flattened, then `logger.printable`, then `&` as `&amp;` and `<` as `&lt;`,
then each `|` not already escaped as `\|` (owner ruling 2026-11-25, X8-Q6).
`>` is kept, so the nested-path sentences (`<sequence> > (gggg,eeee)`)
stay readable in the raw file. Headings, prose and the renderer's own
`**...**` are never touched. It is render-side, so rows already stored by
1.0.x render escaped too.

`manifest.html` interpolated every value raw, as its docstring said. Each
value, the project name included, now goes through `printable` and then
`html.escape` (X8-Q7). The JSON manifest is unchanged.

The export failure row and its console line hold `printable` text, as the
ingest row does (X8-Q4); the key stays the UID as held.
"""
import datetime
import json
import logging
import os
import re
import sqlite3

import pydicom
from pydicom.data import get_testdata_file

from isocenter.manifest import (HTMLManifestRenderer, JSONManifestRenderer,
                                Manifest, ManifestItem)
from isocenter.reporting import ComplianceReport, MarkdownRenderer, _cell
from isocenter.session import DicomSession

ESC = "\x1b"
SCRIPT = "<script>alert(1)</script>"
UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


def _render(tmp_path, **fields):
    report = ComplianceReport(
        generated_at=datetime.datetime(2026, 11, 25, 12, 0, 0), **fields)
    out = tmp_path / "report.md"
    MarkdownRenderer().render(report, str(out))
    return out.read_text(encoding="utf-8")


def _table(text, heading, end):
    section = text.split(heading, 1)[1].split(end, 1)[0]
    # The first line is the rest of the heading.
    return [line for line in section.splitlines()[1:] if line.strip()
            and not line.startswith(">") and not line.startswith("*")]


def test_cell_order_and_idempotence():
    """`_cell` flattens, escapes controls, `&` then `<`, then pipes not
    already escaped. A writer's `\\|` is not escaped twice (T3c)."""
    assert _cell("a\n  b") == "a b"
    assert _cell(f"x{ESC}y") == "x\\x1by"
    assert _cell("&lt;") == "&amp;lt;"
    assert _cell(SCRIPT) == "&lt;script>alert(1)&lt;/script>"
    assert _cell("seq > (0008,0060) item 0") == "seq > (0008,0060) item 0"
    assert _cell("a|b") == "a\\|b"
    assert _cell("a\\|b") == "a\\|b"
    assert _cell(3) == "3"
    assert _cell(None) == "None"


def test_every_table_line_keeps_its_columns(tmp_path):
    """T3a. A `|` or a newline in the entity column of 3.1, 3.2 and 3.3,
    and in section 4's details, never adds a column or splits a row."""
    text = _render(
        tmp_path,
        data_losses=[("t1", "1.2.3|4", "Tag 0009,1001 not exported", "PRIVATE"),
                     ("t2", "1.2.3\n5", "Tag 0009,1001 not exported", None)],
        scan_gaps=[("t3", "1.2|3", "gap\nhere", "held")],
        declined_remediations=[("t4", "9|9", "reason | with pipe")],
        exceptions=[("t5", "ERROR", "line one\nline | two")])
    for heading, end, columns in (("### 3.1 Data Loss", "### 3.2", 4),
                                  ("### 3.2 Unscanned", "### 3.3", 4),
                                  ("### 3.3 Declined", "## 4.", 3),
                                  ("## 4. Exceptions", "## 5.", 3)):
        lines = _table(text, heading, end)
        assert lines, heading
        for line in lines:
            assert line.startswith("| ") and line.endswith(" |"), (heading, line)
            assert len(UNESCAPED_PIPE.findall(line)) == columns + 1, (heading, line)
    assert "| 1.2.3\\|4 |" in text and "| 1.2.3 5 |" in text
    assert "unrecorded" in text


def test_section_one_escapes_its_values_and_keeps_its_markup(tmp_path):
    """T3h. An external profile path holding `|` is one cell; the grade's
    `**` markup and the headings are byte for byte as before."""
    text = _render(tmp_path, privacy_profile="/tmp/a|b.yaml",
                   deid_method=f"x{ESC}<y>", validation_status="PASS",
                   project_name=f"P{ESC}<b>")
    assert "| Privacy Profile | /tmp/a\\|b.yaml |" in text
    assert "| De-ID Method | x\\x1b&lt;y> |" in text
    assert "| **Validation Status** | **PASS** |" in text
    assert "**Project:** P\\x1b&lt;b>" in text
    assert "## 4. Exceptions & Errors" in text
    assert "## 3. Data Loss & Unscanned Content" in text
    section_one = text.split("## 2.", 1)[0]
    assert ESC not in section_one


def _write(path, sop, pid="PAT"):
    ds = pydicom.dcmread(get_testdata_file("CT_small.dcm"))
    ds.PatientID = pid
    ds[0x00080018] = pydicom.DataElement(
        0x00080018, "UI", sop, validation_mode=pydicom.config.IGNORE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with pydicom.config.disable_value_validation():
        ds.save_as(path)


def test_a_refused_export_renders_escaped_in_the_report(tmp_path, caplog,
                                                        capfd):
    """T3b and T3g. A UID holding `<script>` or ESC, refused at export:
    report.md holds neither raw; the stored row and the console line hold
    `\\x1b`, and the row's key is the UID as held."""
    src = tmp_path / "in"
    _write(str(src / "a.dcm"), SCRIPT)
    _write(str(src / "b.dcm"), f"A{ESC}B")
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        session.ingest(str(src))
        with caplog.at_level(logging.ERROR, logger="isocenter"):
            try:
                session.export(str(tmp_path / "out"))
            except Exception:  # pylint: disable=broad-except
                pass
        session.generate_report(str(tmp_path / "report.md"))

    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert SCRIPT not in text and ESC not in text
    assert "&lt;script>alert(1)&lt;/script>" in text
    assert "A\\x1bB" in text

    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT entity_uid, details FROM audit_log "
                            "WHERE action_type='ERROR'").fetchall()
    keyed = {key: detail for key, detail in rows}
    assert f"A{ESC}B" in keyed and SCRIPT in keyed, rows
    assert ESC not in keyed[f"A{ESC}B"] and "A\\x1bB" in keyed[f"A{ESC}B"]

    console = [r.getMessage() for r in caplog.records
               if r.levelno == logging.ERROR and "Export failed" in r.getMessage()]
    assert len(console) == 2, console
    assert all(ESC not in line for line in console), console
    assert any("A\\x1bB" in line for line in console), console

    # The worker's own stderr line, written in another process. (pydicom's
    # own warnings on stderr quote the raw UID; they are not ours.)
    err = capfd.readouterr().err
    assert "ERROR: Export failed for instance A\\x1bB: " in err, err
    assert f"ERROR: Export failed for instance A{ESC}B" not in err, err
    assert f"ERROR: A{ESC}B" not in err, err


def test_rows_stored_raw_by_a_1_0_store_render_escaped(tmp_path):
    """T3d. Rows written straight into the table, as a 1.0.x store holds
    them, render escaped: the escaping is the renderer's."""
    db = str(tmp_path / "s.db")
    with DicomSession(persistence_file=db) as session:
        session.save(sync=True)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO audit_log (timestamp, action_type, entity_uid, "
            "details) VALUES (?, ?, ?, ?)",
            ("2026-01-01T00:00:00", "ERROR", "k",
             f"Export failed for instance {SCRIPT}: x{ESC}y & z"))
        conn.execute(
            "INSERT INTO audit_log (timestamp, action_type, entity_uid, "
            "details, loss_scope) VALUES (?, ?, ?, ?, ?)",
            ("2026-01-01T00:00:01", "DATA_LOSS", "1.2.3|4\n5",
             "Tag (0088,0200) > 0008,0060 not exported", "STANDARD"))
    with DicomSession(persistence_file=db) as session:
        session.generate_report(str(tmp_path / "report.md"))
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert SCRIPT not in text and ESC not in text
    assert "&lt;script>alert(1)&lt;/script>: x\\x1by &amp; z" in text
    assert "| 1.2.3\\|4 5 |" in text
    assert "Tag (0088,0200) > 0008,0060 not exported" in text


def _manifest(**item):
    fields = dict(patient_id="<i>PAT</i>", study_instance_uid="1.2",
                  series_instance_uid="1.2.3", sop_instance_uid=SCRIPT,
                  file_path=f"in/a&b{ESC}.dcm", modality="CT",
                  manufacturer="Acme", model_name="M")
    fields.update(item)
    return Manifest(generated_at="2026-11-25T12:00:00",
                    items=[ManifestItem(**fields)],
                    project_name=f"<b>Proj</b>{ESC}")


def test_the_html_manifest_escapes_every_value(tmp_path):
    """T3e. Red before #1021: `<td><i>PAT</i></td>` and a raw `<script>`."""
    out = tmp_path / "manifest.html"
    HTMLManifestRenderer().render(_manifest(), str(out))
    html = out.read_text(encoding="utf-8")
    assert "<i>PAT</i>" not in html and SCRIPT not in html and ESC not in html
    assert "<td>&lt;i&gt;PAT&lt;/i&gt;</td>" in html
    assert "<td>&lt;script&gt;alert(1)&lt;/script&gt;</td>" in html
    assert "<td><code>in/a&amp;b\\x1b.dcm</code></td>" in html
    assert "<title>Isocenter Manifest - &lt;b&gt;Proj&lt;/b&gt;\\x1b</title>" in html
    assert "<strong>Project:</strong> &lt;b&gt;Proj&lt;/b&gt;\\x1b &bull;" in html


def test_the_html_manifest_writes_no_source_file_as_an_empty_cell(tmp_path):
    out = tmp_path / "manifest.html"
    HTMLManifestRenderer().render(_manifest(file_path=None), str(out))
    assert "<td><code></code></td>" in out.read_text(encoding="utf-8")


def test_the_json_manifest_is_unchanged(tmp_path):
    """T3f. The control: JSON already escapes ESC, and `<` is text there."""
    out = tmp_path / "manifest.json"
    JSONManifestRenderer().render(_manifest(), str(out))
    assert out.read_text(encoding="utf-8") == (
        '{\n'
        '  "generated_at": "2026-11-25T12:00:00",\n'
        '  "project_name": "<b>Proj</b>\\u001b",\n'
        '  "total_files": 1,\n'
        '  "items": [\n'
        '    {\n'
        '      "patient_id": "<i>PAT</i>",\n'
        '      "study_instance_uid": "1.2",\n'
        '      "series_instance_uid": "1.2.3",\n'
        '      "sop_instance_uid": "<script>alert(1)</script>",\n'
        '      "file_path": "in/a&b\\u001b.dcm",\n'
        '      "modality": "CT",\n'
        '      "manufacturer": "Acme",\n'
        '      "model_name": "M",\n'
        '      "anonymized": false,\n'
        '      "phi_policy": null,\n'
        '      "phi_policy_base": null\n'
        '    }\n'
        '  ]\n'
        '}')
    assert json.loads(out.read_text(encoding="utf-8"))["project_name"] == (
        f"<b>Proj</b>{ESC}")


def _hostile(name):
    """A value no cell may render raw: `<name>`, a pipe and an ESC."""
    return f"<{name}>|{ESC}"


def _escaped_cell(name):
    return f"&lt;{name}>\\|\\x1b"


def test_every_report_cell_is_escaped_column_by_column(tmp_path):
    """T3a/T3h, cell by cell (review of X8a, round 1, finding 2). Every data
    cell of every table, section 2's action column included, holds its own
    marker; none may reach a table raw. Red if any one `_cell` is dropped.
    Section 5's prose quotes Validation Status, Total Instances and De-ID
    Method as held (X8-Q6 rules on cells only), so the raw check reads the
    text before `## 5.`.
    """
    text = _render(
        tmp_path,
        project_name=_hostile("project"),
        privacy_profile=_hostile("profile"),
        deid_method=_hostile("deid"),
        validation_status=_hostile("status"),
        total_patients=_hostile("patients"),
        total_instances=_hostile("instances"),
        instances_written=_hostile("written"),
        instances_requested=_hostile("requested"),
        audit_summary={_hostile("action"): _hostile("count")},
        data_losses=[(_hostile("l0"), _hostile("l1"), _hostile("l2"),
                      _hostile("l3"))],
        scan_gaps=[(_hostile("g0"), _hostile("g1"), _hostile("g2"),
                    _hostile("g3"))],
        declined_remediations=[(_hostile("d0"), _hostile("d1"),
                                _hostile("d2"))],
        exceptions=[(_hostile("e0"), _hostile("e1"), _hostile("e2"))])
    names = ["project", "profile", "deid", "status", "patients", "instances",
             "written", "requested", "action", "count",
             "l0", "l1", "l2", "l3", "g0", "g1", "g2", "g3",
             "d0", "d1", "d2", "e0", "e1", "e2"]
    # Section 5's prose (Grade Basis, PHI Scan) is left out: those are the
    # library's own values. Its Methodology line quotes De-ID Method
    # through the manifest's escape (owner ruling 2026-11-30), so `<deid>`
    # is raw nowhere in the file.
    assert "<deid>" not in text
    cells = text.split("## 5. Validation & Verification", 1)[0]
    assert f"| **Validation Status** | **{_escaped_cell('status')}** |" in cells
    assert f"| Total Instances | {_escaped_cell('instances')} |" in cells
    for name in names:
        assert f"<{name}>" not in cells, name
        assert _escaped_cell(name) in cells, name
    assert ESC not in cells


#: Each manifest column, in the order of its `<th>`.
MANIFEST_COLUMNS = ["patient_id", "study_instance_uid", "series_instance_uid",
                    "modality", "manufacturer", "model_name",
                    "sop_instance_uid", "file_path"]
#: After File Path, since #724.
POLICY_COLUMNS = ["phi_policy_base", "phi_policy"]


def test_the_html_manifest_escapes_each_column_in_its_cell(tmp_path):
    """T3e, column by column (review of X8a, round 1, finding 2). Every
    value of the row, and the generation time, holds its own marker; each
    must reach its own cell escaped. Red if any one `esc` is dropped."""
    manifest = Manifest(
        generated_at=_hostile("generated_at"),
        items=[ManifestItem(**{c: _hostile(c)
                               for c in MANIFEST_COLUMNS + POLICY_COLUMNS})],
        project_name=_hostile("project"))
    out = tmp_path / "manifest.html"
    HTMLManifestRenderer().render(manifest, str(out))
    html = out.read_text(encoding="utf-8")
    assert ESC not in html

    def escaped(name):
        return f"&lt;{name}&gt;|\\x1b"

    for name in MANIFEST_COLUMNS + POLICY_COLUMNS + ["generated_at", "project"]:
        assert f"<{name}>" not in html, name
    row = html.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    cells = re.findall(r"<td>(.*?)</td>", row)
    assert cells == [escaped(c) for c in MANIFEST_COLUMNS[:-1]] + [
        f"<code>{escaped('file_path')}</code>"] + [
            escaped(c) for c in POLICY_COLUMNS], cells
    assert f"<strong>Generated:</strong> {escaped('generated_at')} &bull;" in html


# -- Owner rulings 2026-11-30, at the rebase onto X6 (#1216) ------------------

def test_the_methodology_line_is_escaped_as_the_manifest_escapes(tmp_path):
    """Section 5's Methodology line wrote `deid_method` raw: a custom
    profile's name or path holding `<` or ESC reached the file as it was.
    It now goes through the manifest's own escape, `printable` and then
    `html.escape` (owner ruling 2026-11-30), so `>` and a quote are
    entities here too. Red before: the line held ESC and `<y>`."""
    text = _render(tmp_path, deid_method=f"x{ESC}<y>&'q'")
    section_five = text.split("## 5. Validation & Verification", 1)[1]
    assert ("*   **Methodology:** x\\x1b&lt;y&gt;&amp;&#x27;q&#x27;. "
            in section_five), section_five
    assert ESC not in text and "<y>" not in text


def test_a_built_in_profiles_methodology_line_writes_its_quotes_as_entities(
        tmp_path):
    """The measured effect of that ruling on a report with no hostile
    value: a built-in profile's method names it in quotes, and the
    manifest's escape writes each quote as `&#x27;`. Section 1's De-ID
    Method cell renders the same value through `_cell`, which keeps the
    quotes. Pinned so that the difference is a reviewed fact, not a
    surprise."""
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        session.configuration.privacy_profile = "basic"
        session.generate_report(str(tmp_path / "report.md"))
    text = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert ("*   **Methodology:** Profile &#x27;basic@2026c&#x27; (PS3.15 "
            "Annex E Table E.1-1, edition 2026c): " in text), text
    assert ("| De-ID Method | Profile 'basic@2026c' (PS3.15 Annex E Table "
            "E.1-1, edition 2026c): " in text), text


def test_export_errors_first_uid_is_printable(tmp_path):
    """`ExportError`'s message ends `First: <SOP Instance UID>: <reason>`
    (X6, #1083). The UID now goes through `printable`, as the row and the
    console line do (owner ruling 2026-11-30); `failures` keeps the UID as
    held, because it is the key a caller looks the instance up by. Red
    before: the message held ESC."""
    from isocenter.io_handlers import ExportError

    src = tmp_path / "in"
    _write(str(src / "b.dcm"), f"A{ESC}B")
    with DicomSession(persistence_file=str(tmp_path / "s.db")) as session:
        session.ingest(str(src))
        try:
            session.export(str(tmp_path / "out"), show_progress=False)
        except ExportError as exc:
            raised = exc
        else:
            raise AssertionError("the export did not raise ExportError")
    message = str(raised)
    assert ESC not in message, message
    assert "First: A\\x1bB: " in message, message
    assert raised.failures[0][0] == f"A{ESC}B", raised.failures


def test_a_wfdb_export_errors_reason_is_printable():
    """On the `wfdb` path the reason repeats the UID: `WfdbExporter`
    writes `WFDB export failed for instance <uid>: ...` and keeps it as
    the failure's details, and `_WfdbFormat.error` hands that list to
    `ExportError` when every record failed. So the reason, not only the
    `First:` UID, must go through `printable` (owner ruling 2026-11-30),
    or the raw UID comes back into the message. The DICOM path's reason
    is printable already, so only this shape notices. Red before: the
    message held ESC after `instance `."""
    from types import SimpleNamespace

    from isocenter.io_handlers import ExportError
    from isocenter.session import _WfdbFormat

    uid = f"A{ESC}B"
    failures = [(uid, f"WFDB export failed for instance {uid}: "
                      "ValueError: x")]
    raised = _WfdbFormat.error(
        "out", None, SimpleNamespace(failures=failures, value=[]))
    assert isinstance(raised, ExportError), raised
    message = str(raised)
    assert ESC not in message, message
    assert ("First: A\\x1bB: WFDB export failed for instance A\\x1bB: "
            "ValueError: x") in message, message
    assert raised.failures == failures, raised.failures


def test_write_trees_first_error_is_printable(tmp_path, monkeypatch):
    """`write_tree()`'s `RuntimeError` quotes its first error as the row
    spells it (X6, #1077). The row is printable (#1021), so the error is
    too, whether the error is an exception or prose. Red before: the
    message held ESC."""
    from isocenter import io_handlers
    from isocenter.io_handlers import DicomExporter, ExportOutcome

    from test_an_export_failure_is_spelled_in_this_librarys_words import (
        _hand_built_patient)

    for error, spelled in (
            (ValueError(f"a value {ESC}[31m held"),
             "ValueError: a value \\x1b[31m held"),
            (f"stopped {ESC}[0m", "stopped \\x1b[0m")):
        def failed(_worker, tasks, error=error, **_kwargs):
            return [ExportOutcome(ok=False, output_path="", error=error)
                    for _ in tasks]

        monkeypatch.setattr(io_handlers, "run_parallel", failed)
        patient, _inst = _hand_built_patient()
        try:
            DicomExporter.write_tree(patient, str(tmp_path / "out"),
                                     show_progress=False)
        except RuntimeError as exc:
            message = str(exc)
        else:
            raise AssertionError("write_tree did not raise")
        assert message == (f"Export incomplete. 1 failed. First error: "
                           f"{spelled}"), message
