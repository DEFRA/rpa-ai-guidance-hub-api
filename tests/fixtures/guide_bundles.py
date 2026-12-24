"""Zip files of guides with a manifest, as an admin uploads them. All text is invented."""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

from tests.fixtures import word_documents

SHAREPOINT = "https://example.sharepoint.com/:w:/r/teams/Team1234/Claims"
DEFAULTS = {
    "schemes": ["Countryside Stewardship"],
    "owner": "owner@example.com",
    "goal": "Process a claim",
    "requirements": "Know the scheme",
    "systems": ["CRM"],
    "audience": ["Caseworker"],
}


def guide(file: str = "Claims.docx", **details: Any) -> dict[str, Any]:
    return {
        "file": file,
        "versionNumber": "1.0",
        "sourceLink": f"{SHAREPOINT}/{file.replace(' ', '%20')}?d=w1&csf=1",
        **details,
    }


def manifest(*guides: dict[str, Any], **defaults: Any) -> bytes:
    return json.dumps(
        {"defaults": {**DEFAULTS, **defaults}, "guides": list(guides)}
    ).encode()


def zipped(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def bundle(*guides: dict[str, Any], **files: bytes) -> bytes:
    """A zip of `guides`, each with a smallest valid document unless `files`, by name
    without its suffix, gives another."""
    documents = {
        each["file"]: files.get(
            each["file"].removesuffix(".docx"), word_documents.minimal()
        )
        for each in guides
    }
    return zipped({"manifest.json": manifest(*guides), **documents})
