"""The zip file of a batch: Word documents, and the manifest that names them.

The manifest is at the top of the zip or in one folder, as compressing a folder leaves
it, and names each document by its path from there. A path in the zip only ever finds a
document within it: nothing is unpacked to a path the zip gives.
"""

from __future__ import annotations

import dataclasses
import hashlib
import pathlib
import unicodedata
import zipfile
import zlib
from typing import IO, TYPE_CHECKING

from app.guide_batches import manifest, models

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_MIB = 1024 * 1024

MAX_FILES = 500
MAX_FILE_BYTES = 100 * _MIB
MAX_UNPACKED_BYTES = 1024 * _MIB
MAX_MANIFEST_BYTES = 5 * _MIB

# What reading a damaged, encrypted or unusually compressed file raises.
_UNREADABLE = (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError, OSError)

_WORD_SUFFIX = ".docx"
# What macOS adds to a zip, and what Word leaves beside a document that is open.
_MAC_FOLDER = "__MACOSX"
_LOCK_FILE = "~$"


class RefusedBundleError(ValueError):
    """Raised for a zip file that is not a batch, with everything wrong with it."""

    def __init__(self, problems: Sequence[models.Problem]) -> None:
        super().__init__("; ".join(problem.message for problem in problems))
        self.problems = tuple(problems)


@dataclasses.dataclass(frozen=True)
class Bundle:
    guides: tuple[manifest.GuideDetails, ...]
    _archive: zipfile.ZipFile
    _documents: Mapping[str, zipfile.ZipInfo]

    def read(self, guide: manifest.GuideDetails) -> bytes:
        """The guide's document."""
        return self._archive.read(self._documents[_normal(guide.file)])


def opened(file: IO[bytes]) -> Bundle:
    """The batch in `file`, once its manifest and every document have been checked.

    Raises:
        RefusedBundleError: if anything is wrong with it.
    """
    try:
        archive = zipfile.ZipFile(file)
    except zipfile.BadZipFile as malformed:
        message = "The file is not a zip file"
        raise _refused(message) from malformed

    files = {
        _normal(info.filename): info for info in archive.infolist() if _wanted(info)
    }

    _refuse_too_large(files)

    root, listing = _manifest(archive, files)
    guides, problems = manifest.read(listing)
    documents = {
        str(pathlib.PurePosixPath(path).relative_to(root)): info
        for path, info in files.items()
        if pathlib.PurePosixPath(path).is_relative_to(root)
    }

    problems += _document_problems(archive, guides, documents)

    # A guide whose details are refused is not known, so its document would be too.
    if not problems:
        problems = _not_listed(guides, documents)

    if problems:
        raise RefusedBundleError(problems)

    return Bundle(tuple(guides), archive, documents)


def _normal(path: str) -> str:
    """A path as it is compared: macOS writes accents apart from their letters, and
    some Windows tools write backslashes."""
    return unicodedata.normalize("NFC", path.replace("\\", "/")).removeprefix("./")


def _wanted(info: zipfile.ZipInfo) -> bool:
    path = pathlib.PurePosixPath(_normal(info.filename))
    return not (
        info.is_dir() or _MAC_FOLDER in path.parts or path.name.startswith(_LOCK_FILE)
    )


def _refuse_too_large(files: Mapping[str, zipfile.ZipInfo]) -> None:
    """Refuse before unpacking. A file's stated size can be trusted for this, as no more
    than that is ever read from it."""
    if len(files) > MAX_FILES:
        message = f"The zip file has {len(files)} files, more than {MAX_FILES}"
        raise _refused(message)

    too_large = [
        path for path, info in files.items() if info.file_size > MAX_FILE_BYTES
    ]

    if too_large:
        message = f"Larger than {MAX_FILE_BYTES // _MIB}MB: {', '.join(too_large)}"
        raise _refused(message)

    if sum(info.file_size for info in files.values()) > MAX_UNPACKED_BYTES:
        message = f"The zip file unpacks to more than {MAX_UNPACKED_BYTES // _MIB}MB"
        raise _refused(message)


def _manifest(
    archive: zipfile.ZipFile, files: Mapping[str, zipfile.ZipInfo]
) -> tuple[pathlib.PurePosixPath, bytes]:
    """The folder the manifest is in, and its content."""
    found = [
        path for path in files if pathlib.PurePosixPath(path).name == manifest.NAME
    ]

    if len(found) != 1:
        message = f"The zip file must have one {manifest.NAME}, not {len(found)}"
        raise _refused(message, models.ProblemCode.INVALID_MANIFEST)

    [path] = found
    if files[path].file_size > MAX_MANIFEST_BYTES:
        message = f"{manifest.NAME} is larger than {MAX_MANIFEST_BYTES // _MIB}MB"
        raise _refused(message, models.ProblemCode.INVALID_MANIFEST)

    try:
        content = archive.read(files[path])
    except _UNREADABLE as unreadable:
        message = f"{manifest.NAME} cannot be read from the zip file"
        raise _refused(message, models.ProblemCode.INVALID_MANIFEST) from unreadable

    return pathlib.PurePosixPath(path).parent, content


def _document_problems(
    archive: zipfile.ZipFile,
    guides: Sequence[manifest.GuideDetails],
    documents: Mapping[str, zipfile.ZipInfo],
) -> list[models.Problem]:
    problems = []
    seen: set[str] = set()

    for guide in guides:
        path = _normal(guide.file)

        if path in seen:
            problems.append(
                models.Problem(
                    models.ProblemCode.DUPLICATE_GUIDE,
                    "More than one guide has this document",
                    guide.file,
                )
            )
            continue

        seen.add(path)
        problem = _document_problem(archive, guide, documents.get(path))

        if problem is not None:
            problems.append(problem)

    return problems


def _document_problem(
    archive: zipfile.ZipFile,
    guide: manifest.GuideDetails,
    info: zipfile.ZipInfo | None,
) -> models.Problem | None:
    if info is None:
        return models.Problem(
            models.ProblemCode.FILE_MISSING,
            "The document is not in the zip file",
            guide.file,
        )

    try:
        with archive.open(info) as document:
            digest = _digest(document)
    except _UNREADABLE:
        return models.Problem(
            models.ProblemCode.FILE_UNREADABLE,
            "The document cannot be read from the zip file: it is damaged or has a "
            "password",
            guide.file,
        )

    if guide.sha256 is not None and guide.sha256.lower() != digest:
        return models.Problem(
            models.ProblemCode.INVALID_DETAILS,
            "The document has changed since the manifest was made",
            guide.file,
            "sha256",
        )

    return None


def _digest(document: IO[bytes]) -> str:
    digest = hashlib.sha256()
    while chunk := document.read(_MIB):
        digest.update(chunk)

    return digest.hexdigest()


def _not_listed(
    guides: Sequence[manifest.GuideDetails],
    documents: Mapping[str, zipfile.ZipInfo],
) -> list[models.Problem]:
    listed = {_normal(guide.file) for guide in guides}
    return [
        models.Problem(
            models.ProblemCode.FILE_NOT_LISTED,
            f"The document is in the zip file but not in {manifest.NAME}",
            path,
        )
        for path in documents
        if path.lower().endswith(_WORD_SUFFIX) and path not in listed
    ]


def _refused(
    message: str, code: models.ProblemCode = models.ProblemCode.INVALID_ZIP
) -> RefusedBundleError:
    return RefusedBundleError([models.Problem(code, message)])
