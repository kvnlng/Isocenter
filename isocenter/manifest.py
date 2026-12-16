"""The export manifest: one entry per instance, rendered as JSON or HTML."""
from dataclasses import dataclass, asdict
from typing import List, Optional, Protocol
import html as _html
import json

from .logger import printable


@dataclass
class ManifestItem:
    """
    Represents a single exported file or instance in the manifest.

    Attributes:
        patient_id (str): The Patient ID.
        study_instance_uid (str): The Study Instance UID.
        series_instance_uid (str): The Series Instance UID.
        sop_instance_uid (str): The SOP Instance UID.
        file_path (Optional[str]): The path of the file the instance was
            ingested from, as `ingest()` walked it (relative when the
            directory given was relative), not a path in any export.
            `Session.generate_manifest` reads `instance.source_path`, so
            the path survives `redact()` detaching the instance from its
            file (#794). `None` (JSON `null`, an empty HTML cell) for an
            instance that has no source file.
        modality (str): Modality code (e.g. CT, MR).
        manufacturer (str): Manufacturer name.
        model_name (str): Model name.
        anonymized (bool): True when the last tag-policy PHI scan left no
            identifier unremediated on this instance's patient, study or
            instance, and none of the three has been edited since -- each
            carries `PhiStatus.REMEDIATED` or `PhiStatus.CLEARED` at its
            current revision. Not "`anonymize()` ran": an input the scan
            found clean reads True after `audit()` alone. Not a statement
            about burned-in pixel text, which the tag scan does not read.
            A remediation inside a sequence counts as one on its instance.
            False when the status does not establish it: never scanned,
            edited since, or a remediation declined on it or inside it in
            its last pass. False by default.
        phi_policy (Optional[str]): The fingerprint (`"v1:"` and 64 hex
            digits) of the policy that the patient's, the study's and the
            instance's current PHI statuses were all recorded under (#724).
            `None` (JSON `null`, an empty HTML cell) when any of the three
            holds no current status or the three name different policies.
        phi_policy_base (Optional[str]): That policy's base, as a person
            reads it (`basic@2026c`, `floor over basic@2026c`, `none`, or an
            external profile's path); `None` exactly when `phi_policy` is.
    """
    patient_id: str
    study_instance_uid: str
    series_instance_uid: str
    sop_instance_uid: str

    # File details. There is deliberately no size: nothing measured a file
    # for the manifest, and the keys that said `0` were deleted (#794).
    file_path: Optional[str] = ""

    # Optional metadata
    modality: str = ""
    manufacturer: str = ""
    model_name: str = ""

    # Processing details
    #
    # False by default: an item nobody described has not been shown to be
    # anonymized. A True default would claim `"anonymized": true` for every
    # instance a caller did not describe.
    anonymized: bool = False

    # The policy the three statuses share (#724). Last and defaulted, so an
    # item built positionally keeps its meaning; None is "no one policy",
    # never "the policy in force".
    phi_policy: Optional[str] = None
    phi_policy_base: Optional[str] = None


@dataclass
class Manifest:
    """
    Collection of manifest items representing the entire export session.

    Attributes:
        generated_at (str): ISO timestamp of generation.
        items (List[ManifestItem]): The list of file entries.
        project_name (str): Name of the project/session.
        total_files (int): Total count of files.
    """
    generated_at: str
    items: List[ManifestItem]
    project_name: str = "Isocenter Session"
    total_files: int = 0

    def to_dict(self):
        """
        Converts the manifest to a dictionary for JSON serialization.

        Returns:
            dict: `generated_at`, `project_name`, `total_files` and
            `items` (each a dict of its `ManifestItem` fields).
            `total_files` is computed from `items`, not read from the
            field of the same name.
        """
        return {
            "generated_at": self.generated_at,
            "project_name": self.project_name,
            "total_files": len(self.items),
            "items": [asdict(i) for i in self.items]
        }


class ManifestRenderer(Protocol):
    """Protocol for a manifest renderer."""

    def render(self, manifest: Manifest, output_path: str) -> None:
        """
        Renders the manifest to the specified file.

        Args:
            manifest (Manifest): The manifest data.
            output_path (str): The destination file path.
        """
        ...


class JSONManifestRenderer:
    """Renders the manifest as a JSON file."""

    def render(self, manifest: Manifest, output_path: str) -> None:
        """Writes `manifest.to_dict()` to `output_path` as indented JSON.

        Args:
            manifest (Manifest): The manifest data.
            output_path (str): The destination file path, overwritten.
        """
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(manifest.to_dict(), f, indent=2)


def _escaped(value) -> str:
    """`value` as the HTML manifest writes it (#1021).

    `str()` of it, with each character that is not printable written as
    its escape (`logger.printable`), and then through `html.escape`, so
    `<`, `>`, `&` and a quote are entities.

    Args:
        value: The value, of any type.

    Returns:
        str: The escaped text.
    """
    # One escape for two documents: the HTML manifest's cells, and the
    # report's section 5 Methodology line, which the owner ruled is
    # escaped the same way (2026-11-30). A second spelling of it in
    # `reporting.py` would drift from this one.
    return _html.escape(printable(str(value)))


class HTMLManifestRenderer:
    """Renders the manifest as a standalone HTML file."""

    def render(self, manifest: Manifest, output_path: str) -> None:
        """Writes the manifest to `output_path` as one HTML table.

        One row per item. Every value, the project name and the
        generation time included, is written with each character that is
        not printable as its escape (`logger.printable`: ESC is ``\\x1b``)
        and then through `html.escape`: `<` is `&lt;`, `>` is `&gt;`, `&`
        is `&amp;` and a quote is an entity (#1021). An instance with no
        source file is an empty File Path cell, and one whose statuses
        share no policy has empty PHI Policy cells (#724).

        Args:
            manifest (Manifest): The manifest data.
            output_path (str): The destination file path, overwritten.
        """
        # Until #1021 every value was interpolated raw, as this docstring
        # said: a Patient ID of `<i>PAT</i>` (legal in LO) was rendered as
        # italics, a source SOP Instance UID of `<script>...</script>` was
        # a script in the page, and an ESC in a path stayed raw. The HTML
        # layout is documented as internal (analytics.md), so this was a
        # `Breaking` entry. The JSON manifest is unchanged: JSON escapes
        # ESC itself, and `<` is text there.
        esc = _escaped
        project = esc(manifest.project_name)
        # Basic accessible HTML table
        html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Isocenter Manifest - {project}</title>
    <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; margin: 2rem; color: #333; }}
        h1 {{ margin-bottom: 0.5rem; }}
        .meta {{ color: #666; margin-bottom: 2rem; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
        th, td {{ text-align: left; padding: 0.75rem; border-bottom: 1px solid #ddd; }}
        th {{ background-color: #f8f9fa; font-weight: 600; position: sticky; top: 0; }}
        tr:hover {{ background-color: #f5f5f5; }}
        .badge {{ padding: 0.25rem 0.5rem; border-radius: 4px; font-size: 0.8rem; font-weight: 600; }}
        .badge-success {{ background-color: #d4edda; color: #155724; }}
    </style>
</head>
<body>
    <h1>Data Manifest</h1>
    <div class="meta">
        <strong>Project:</strong> {project} &bull;
        <strong>Generated:</strong> {esc(manifest.generated_at)} &bull;
        <strong>Files:</strong> {len(manifest.items)}
    </div>

    <table>
        <thead>
            <tr>
                <th>Patient ID</th>
                <th>Study UID</th>
                <th>Series UID</th>
                <th>Modality</th>
                <th>Manufacturer</th>
                <th>Model</th>
                <th>SOP Instance UID</th>
                <th>File Path</th>
                <th>PHI Policy Base</th>
                <th>PHI Policy</th>
            </tr>
        </thead>
        <tbody>
"""
        for item in manifest.items:
            html += f"""
            <tr>
                <td>{esc(item.patient_id)}</td>
                <td>{esc(item.study_instance_uid)}</td>
                <td>{esc(item.series_instance_uid)}</td>
                <td>{esc(item.modality)}</td>
                <td>{esc(item.manufacturer)}</td>
                <td>{esc(item.model_name)}</td>
                <td>{esc(item.sop_instance_uid)}</td>
                <td><code>{"" if item.file_path is None else esc(item.file_path)}</code></td>
                <td>{"" if item.phi_policy_base is None else esc(item.phi_policy_base)}</td>
                <td>{"" if item.phi_policy is None else esc(item.phi_policy)}</td>
            </tr>
"""
        html += """
        </tbody>
    </table>
</body>
</html>
"""
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(html)


def get_manifest_renderer(format: str):
    """The renderer for `generate_manifest(format=)`: `'json'` or `'html'`,
    exactly.

    Args:
        format (str): `'json'` or `'html'`.

    Returns:
        JSONManifestRenderer | HTMLManifestRenderer: A new renderer for the
        format.

    Raises:
        ValueError: For any other spelling, `None` and case variants
            (`'HTML'`) included.
    """
    if format == "json":
        return JSONManifestRenderer()
    if format == "html":
        return HTMLManifestRenderer()
    raise ValueError(
        f"Unsupported manifest format: {format!r}; the accepted "
        f"spellings are 'html' or 'json'")


def generate_manifest_file(manifest: Manifest, output_path: str, format: str = "html"):
    """
    Generates a manifest file in the requested format.

    Args:
        manifest (Manifest): The manifest object to export.
        output_path (str): The destination file path.
        format (str): 'json' or 'html', exactly.

    Raises:
        ValueError: If format is any other spelling (`get_manifest_renderer`).
    """
    get_manifest_renderer(format).render(manifest, output_path)
