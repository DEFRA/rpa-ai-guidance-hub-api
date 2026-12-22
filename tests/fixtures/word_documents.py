"""Word documents as uploaded, for tests that need the bytes of a real one."""

from __future__ import annotations

import base64
import io
import itertools
import zipfile
from typing import TYPE_CHECKING
from xml.sax import saxutils

import docx
from docx.opc import packuri
from docx.oxml.ns import qn

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    import docx.document
    import docx.text.paragraph


def minimal() -> bytes:
    """The smallest valid .docx, used where only the bytes matter."""
    buffer = io.BytesIO()
    docx.Document().save(buffer)
    return buffer.getvalue()


def with_part(name: str, rewrite: Callable[[bytes], bytes]) -> bytes:
    """The smallest valid .docx, with its part `name` rewritten."""
    buffer = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(minimal())) as source,
        zipfile.ZipFile(buffer, "w") as target,
    ):
        for item in source.infolist():
            blob = source.read(item.filename)
            target.writestr(item, rewrite(blob) if item.filename == name else blob)
    return buffer.getvalue()


def not_an_office_package() -> bytes:
    """A zip archive with none of an Office package's parts."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        target.writestr("notes.txt", "Not a document")
    return buffer.getvalue()


def not_a_word_document() -> bytes:
    """An Office package whose main part says it is a spreadsheet."""
    return with_part(
        "[Content_Types].xml",
        lambda blob: blob.replace(
            b"wordprocessingml.document.main+xml", b"spreadsheetml.sheet.main+xml"
        ),
    )


def with_malformed_xml() -> bytes:
    """A .docx whose main part is not well-formed XML, though its package is sound."""
    return with_part("word/document.xml", lambda _blob: b"<broken")


_CUSTOM_PROPERTIES = (
    b'<Override PartName="/docProps/custom.xml" ContentType="application/'
    b'vnd.openxmlformats-officedocument.custom-properties+xml"/>'
)
_CUSTOM_PROPERTIES_RELATIONSHIP = (
    b'<Relationship Id="rIdCustom" Type="http://schemas.openxmlformats.org/'
    b'officeDocument/2006/relationships/custom-properties" '
    b'Target="docProps/custom.xml"/>'
)


def with_custom_property(name: str, value: str) -> bytes:
    """The smallest valid .docx, with one custom property, as SharePoint writes its
    own into a file in a library (`_dlc_DocIdUrl`)."""
    return with_custom_properties(
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/'
        'custom-properties" xmlns:vt="http://schemas.openxmlformats.org/'
        'officeDocument/2006/docPropsVTypes">'
        '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" '
        f'name="{name}"><vt:lpwstr>{saxutils.escape(value)}</vt:lpwstr></property>'
        "</Properties>"
    )


def with_custom_properties(part: str) -> bytes:
    """The smallest valid .docx, with `part` as its custom properties part."""
    added = {
        "[Content_Types].xml": lambda blob: blob.replace(
            b"</Types>", _CUSTOM_PROPERTIES + b"</Types>"
        ),
        "_rels/.rels": lambda blob: blob.replace(
            b"</Relationships>", _CUSTOM_PROPERTIES_RELATIONSHIP + b"</Relationships>"
        ),
    }
    buffer = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(minimal())) as source,
        zipfile.ZipFile(buffer, "w") as target,
    ):
        for item in source.infolist():
            blob = source.read(item.filename)
            target.writestr(item, added.get(item.filename, lambda b: b)(blob))
        target.writestr("docProps/custom.xml", part)
    return buffer.getvalue()


def with_external_custom_properties() -> bytes:
    """The smallest valid .docx, whose custom properties relationship points outside
    the package (`TargetMode="External"`), so it has no part to read."""
    return with_part(
        "_rels/.rels",
        lambda blob: blob.replace(
            b"</Relationships>",
            b'<Relationship Id="rIdCustom" Type="http://schemas.openxmlformats.org/'
            b'officeDocument/2006/relationships/custom-properties" '
            b'Target="https://example.com/custom.xml" TargetMode="External"/>'
            b"</Relationships>",
        ),
    )


# One transparent pixel: python-docx reads a picture's header to size its drawing, so
# every picture starts as a real PNG and a metafile is made from it afterwards.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

# The content type Word gives each metafile it saves.
_METAFILE_TYPES = {"emf": "image/x-emf", "wmf": "image/x-wmf"}


def with_pictures(
    sections: Sequence[tuple[str, Sequence[str]]], cover: Sequence[str] = ()
) -> bytes:
    """A guide whose sections hold pictures in the formats named, in order.

    Each section is a heading and its pictures' formats: "png", "emf" or "wmf".
    `cover` is pictures ahead of the first heading, which the parser drops.
    """
    document = docx.Document()
    serial = itertools.count()

    for picture_format in cover:
        _add_picture(document, document.add_paragraph(), picture_format, next(serial))

    for heading, formats in sections:
        document.add_heading(heading, level=1)
        for picture_format in formats:
            _add_picture(
                document, document.add_paragraph(), picture_format, next(serial)
            )

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _add_picture(
    document: docx.document.Document,
    paragraph: docx.text.paragraph.Paragraph,
    picture_format: str,
    serial: int,
) -> None:
    """Draw a picture, made a metafile by relabelling the part it is held in.

    Bytes after a PNG's end are ignored by its reader, so a serial there keeps each
    picture a part of its own rather than one part shared by every identical PNG.
    """
    run = paragraph.add_run()
    run.add_picture(io.BytesIO(_PNG + str(serial).encode()))

    if picture_format == "png":
        return

    embed = next(run._r.iter(qn("a:blip"))).get(qn("r:embed"))  # noqa: SLF001
    part = document.part.related_parts[embed]
    part.partname = packuri.PackURI(f"/word/media/picture{serial}.{picture_format}")
    part._content_type = _METAFILE_TYPES[picture_format]  # noqa: SLF001
    part._blob = f"{picture_format} picture {serial}".encode()  # noqa: SLF001
