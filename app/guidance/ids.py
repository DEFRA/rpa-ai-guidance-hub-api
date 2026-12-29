"""The ids of what the guidance service stores, and of what it is handed.

Each kind of id has a type of its own, so the type checker refuses one where another
belongs: a document id and a version id travel together everywhere, and swapping them
would otherwise go unnoticed. A `NewType` costs nothing at run time - `DocumentId(x)`
is `x` - and Pydantic validates one as the type beneath it.

**Ours** are uuids, version 7: ordered by when they were minted, so the newest sorts
last in Mongo's `_id` index and in a listing of the bucket. Nothing reads meaning into
that order; `createdAt` is what says which version is newest. They are stored in Mongo
as native UUIDs, and become text only as an S3 prefix or on the wire.

**Other services'** are taken as they are given. cdp-uploader names an upload and a
file, and says nothing about what form those names take, so they are `str` - named,
but not claimed to be uuids.

A `FileId` names one staged document. For a document uploaded on its own it is
cdp-uploader's; for one unpacked from a batch's zip file, which cdp-uploader names only
as a whole, we mint it and its `UploadId`, as version 4 uuids in text. They must be
uuids, as `service.convert` reads only a key made of two.
"""

from __future__ import annotations

import uuid
from typing import NewType

DocumentId = NewType("DocumentId", uuid.UUID)
VersionId = NewType("VersionId", uuid.UUID)
SectionId = NewType("SectionId", uuid.UUID)

UploadId = NewType("UploadId", str)
FileId = NewType("FileId", str)


def new_document_id() -> DocumentId:
    return DocumentId(uuid.uuid7())


def new_version_id() -> VersionId:
    return VersionId(uuid.uuid7())


def new_section_id() -> SectionId:
    return SectionId(uuid.uuid7())


def new_upload_id() -> UploadId:
    return UploadId(str(uuid.uuid4()))


def new_file_id() -> FileId:
    return FileId(str(uuid.uuid4()))
