"""The zip file of a batch: Word documents, and the manifest that names them.

The manifest is at the top of the zip or in one folder, as compressing a folder leaves
it, and names each document by its path from there. A path in the zip only ever finds a
document within it: nothing is unpacked to a path the zip gives.
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import lzma
import pathlib
import unicodedata
import zipfile
import zlib
from compression import zstd
from typing import IO, TYPE_CHECKING

from app.guide_batches import errors, manifest, models

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

_MIB = 1024 * 1024

# What reading a damaged, encrypted or unusually compressed file raises.
_UNREADABLE = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    zstd.ZstdError,
    RuntimeError,
    EOFError,
    OSError,
    # A file name that is not UTF-8, or a place in the zip that cannot be.
    ValueError,
)

_WORD_SUFFIX = ".docx"
# What macOS adds to a zip, and what Word leaves beside a document that is open.
_MAC_FOLDER = "__MACOSX"
_LOCK_FILE = "~$"

MAX_ZIP_BYTES = 1024 * _MIB
MAX_FILES = 500
MAX_DIRECTORY_BYTES = 5 * _MIB
MAX_FILE_BYTES = 100 * _MIB
MAX_UNPACKED_BYTES = 1024 * _MIB
MAX_MANIFEST_BYTES = 5 * _MIB


def _normalise_path(path: str) -> str:
    """A path as it is compared: macOS writes accents apart from their letters, and
    some Windows tools write backslashes."""
    normal = unicodedata.normalize("NFC", path.replace("\\", "/"))
    return str(pathlib.PurePosixPath(normal))


def _is_batch_file(info: zipfile.ZipInfo) -> bool:
    path = pathlib.PurePosixPath(_normalise_path(info.filename))
    return not (
        info.is_dir() or _MAC_FOLDER in path.parts or path.name.startswith(_LOCK_FILE)
    )


def _files_by_path(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    files = [
        (_normalise_path(info.filename), info)
        for info in archive.infolist()
        if _is_batch_file(info)
    ]
    counts = collections.Counter(path for path, _ in files)
    repeated = [path for path, count in counts.items() if count > 1]

    if repeated:
        message = (
            f"In the zip file more than once: {manifest.shorten(', '.join(repeated))}"
        )
        raise _refused_bundle_error(message)

    return dict(files)


def _refuse_if_too_large(files: Mapping[str, zipfile.ZipInfo]) -> None:
    """Refuse before unpacking. A file's stated size can be trusted for this, as no more
    than that is ever read from it."""
    if len(files) > MAX_FILES:
        message = f"The zip file has {len(files)} files, more than {MAX_FILES}"
        raise _refused_bundle_error(message)

    too_large = [
        path for path, info in files.items() if info.file_size > MAX_FILE_BYTES
    ]

    if too_large:
        paths = manifest.shorten(", ".join(too_large))
        message = f"Larger than {MAX_FILE_BYTES // _MIB}MB: {paths}"
        raise _refused_bundle_error(message)

    if sum(info.file_size for info in files.values()) > MAX_UNPACKED_BYTES:
        message = f"The zip file unpacks to more than {MAX_UNPACKED_BYTES // _MIB}MB"
        raise _refused_bundle_error(message)


def _read_file(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """The file's content. `ZipFile.read` would unpack all of it, however much more that
    is than its stated size."""
    with archive.open(info) as file:
        return file.read(info.file_size)


def _read_manifest(
    archive: zipfile.ZipFile, files: Mapping[str, zipfile.ZipInfo]
) -> tuple[pathlib.PurePosixPath, bytes]:
    """The folder the manifest is in, and its content."""
    found = [
        path for path in files if pathlib.PurePosixPath(path).name == manifest.NAME
    ]

    if len(found) != 1:
        message = f"The zip file must have one {manifest.NAME}, not {len(found)}"
        raise _refused_bundle_error(message, models.ProblemCode.INVALID_MANIFEST)

    [path] = found
    if files[path].file_size > MAX_MANIFEST_BYTES:
        message = f"{manifest.NAME} is larger than {MAX_MANIFEST_BYTES // _MIB}MB"
        raise _refused_bundle_error(message, models.ProblemCode.INVALID_MANIFEST)

    try:
        content = _read_file(archive, files[path])
    except _UNREADABLE as unreadable:
        message = f"{manifest.NAME} cannot be read from the zip file"
        raise _refused_bundle_error(
            message, models.ProblemCode.INVALID_MANIFEST
        ) from unreadable

    return pathlib.PurePosixPath(path).parent, content


def _problems_in_documents(
    archive: zipfile.ZipFile,
    named: Sequence[manifest.NamedDocument],
    documents: Mapping[str, zipfile.ZipInfo],
) -> list[models.Problem]:
    problems = []
    seen: set[str] = set()

    for document in named:
        path = _normalise_path(document.file)

        if path in seen:
            problems.append(
                models.Problem(
                    models.ProblemCode.DUPLICATE_GUIDE,
                    "More than one guide has this document",
                    manifest.shorten(document.file),
                )
            )
            continue

        seen.add(path)
        problem = _problem_in_document(archive, document, documents.get(path))

        if problem is not None:
            problems.append(problem)

    return problems


def _problem_in_document(
    archive: zipfile.ZipFile,
    named: manifest.NamedDocument,
    info: zipfile.ZipInfo | None,
) -> models.Problem | None:
    if info is None:
        return models.Problem(
            models.ProblemCode.FILE_MISSING,
            "The document is not in the zip file",
            manifest.shorten(named.file),
        )

    try:
        with archive.open(info) as document:
            digest = _sha256_of_document(document)
    except _UNREADABLE:
        return models.Problem(
            models.ProblemCode.FILE_UNREADABLE,
            "The document cannot be read from the zip file: it is damaged or has a "
            "password",
            manifest.shorten(named.file),
        )

    if named.sha256 is not None and named.sha256.lower() != digest:
        return models.Problem(
            models.ProblemCode.INVALID_DETAILS,
            "The document has changed since the manifest was made",
            manifest.shorten(named.file),
            "sha256",
        )

    return None


def _sha256_of_document(document: IO[bytes]) -> str:
    digest = hashlib.sha256()
    while chunk := document.read(_MIB):
        digest.update(chunk)

    return digest.hexdigest()


def _problems_with_unlisted_documents(
    named: Iterable[manifest.NamedDocument], documents: Iterable[str]
) -> list[models.Problem]:
    listed = {_normalise_path(document.file) for document in named}
    return [
        models.Problem(
            models.ProblemCode.FILE_NOT_LISTED,
            f"The document is in the zip file but not in {manifest.NAME}",
            manifest.shorten(path),
        )
        for path in documents
        if _is_word_document(path) and path not in listed
    ]


def _problems_with_documents_outside(
    root: pathlib.PurePosixPath, files: Iterable[str]
) -> list[models.Problem]:
    return [
        models.Problem(
            models.ProblemCode.FILE_NOT_LISTED,
            f"The document is outside the folder that {manifest.NAME} is in",
            manifest.shorten(path),
        )
        for path in files
        if _is_word_document(path)
        and not pathlib.PurePosixPath(path).is_relative_to(root)
    ]


def _is_word_document(path: str) -> bool:
    return path.lower().endswith(_WORD_SUFFIX)


def _refused_bundle_error(
    message: str, code: models.ProblemCode = models.ProblemCode.INVALID_ZIP
) -> errors.RefusedBundleError:
    return errors.RefusedBundleError([models.Problem(code, message)])


@dataclasses.dataclass(frozen=True)
class Bundle:
    guides: tuple[manifest.GuideDetails, ...]
    _archive: zipfile.ZipFile
    _documents: Mapping[str, zipfile.ZipInfo]

    def read(self, guide: manifest.GuideDetails) -> bytes:
        """The guide's document."""
        return _read_file(self._archive, self._documents[_normalise_path(guide.file)])


def refuse_if_zip_too_large(size: int) -> None:
    """Refuse a zip file by its size, before it is downloaded.

    Raises:
        errors.RefusedBundleError: if it is larger than `MAX_ZIP_BYTES`.
    """
    if size > MAX_ZIP_BYTES:
        message = f"The zip file is larger than {MAX_ZIP_BYTES // _MIB}MB"
        raise _refused_bundle_error(message)


def _refuse_if_directory_too_large(file: IO[bytes]) -> None:
    """Refuse before `ZipFile` reads the list of files, all of which it keeps in memory.
    The size is found as `ZipFile` finds it, so that it reads no more than this allows."""
    end = zipfile._EndRecData(file)  # type: ignore[attr-defined]  # noqa: SLF001

    if end and end[zipfile._ECD_SIZE] > MAX_DIRECTORY_BYTES:  # type: ignore[attr-defined]  # noqa: SLF001
        message = "The zip file lists too many files, or their names are too long"
        raise _refused_bundle_error(message)


def open_bundle(file: IO[bytes]) -> Bundle:
    """The batch in `file`, once its manifest and every document have been checked.

    Raises:
        errors.RefusedBundleError: if anything is wrong with it.
    """
    try:
        _refuse_if_directory_too_large(file)
        archive = zipfile.ZipFile(file)
    except (
        zipfile.BadZipFile,
        NotImplementedError,
        UnicodeDecodeError,
    ) as malformed:
        message = "The file is not a zip file, or is damaged"
        raise _refused_bundle_error(message) from malformed

    files = _files_by_path(archive)
    _refuse_if_too_large(files)

    root, listing = _read_manifest(archive, files)
    guides, named, problems = manifest.read(listing)
    documents = {
        str(pathlib.PurePosixPath(path).relative_to(root)): info
        for path, info in files.items()
        if pathlib.PurePosixPath(path).is_relative_to(root)
    }

    problems += _problems_in_documents(archive, named, documents)

    if named:
        problems += _problems_with_unlisted_documents(named, documents)
        problems += _problems_with_documents_outside(root, files)

    if problems:
        raise errors.RefusedBundleError(problems)

    return Bundle(tuple(guides), archive, documents)
