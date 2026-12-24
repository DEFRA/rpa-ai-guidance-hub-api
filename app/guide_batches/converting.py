"""Converting the guides an admin chose from a batch: each is saved as one uploaded on
its own is, and goes live once its save finishes.

Each guide is converted or refused on its own. Converting one again finishes the same
save, and never starts a second one (see `service.SavingService`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
from typing import TYPE_CHECKING, Any

from app.guidance import errors, records, service, source_links
from app.guidance import schemas as guidance_schemas

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pymongo.asynchronous.database

    from app.guidance import ids as guidance_ids
    from app.guide_batches import models

# How many are started at once, so that a large batch is answered in time.
_CONCURRENCY = 5


class RefusalReason(enum.StrEnum):
    # The hub's guides have changed since the batch was matched with them.
    GUIDE_CHANGED = "guide_changed"
    # The staged document is gone.
    EXPIRED = "expired"
    # The save could not be started: convert it again.
    NOT_STARTED = "not_started"
    UNEXPECTED = "unexpected"


_REASONS: dict[type[errors.SaveRefusedError], RefusalReason] = {
    errors.ReplacedVersionError: RefusalReason.GUIDE_CHANGED,
    errors.NoSuchGuideError: RefusalReason.GUIDE_CHANGED,
    errors.NotStagedError: RefusalReason.EXPIRED,
    errors.NotStartedError: RefusalReason.NOT_STARTED,
}


@dataclasses.dataclass(frozen=True)
class Refusal:
    file_id: guidance_ids.FileId
    reason: RefusalReason
    message: str


async def convert(
    database: pymongo.asynchronous.database.AsyncDatabase,
    saving_service: service.SavingService,
    batch_id: guidance_ids.FileId,
    guides: Sequence[models.BatchGuide],
    converted_by: guidance_schemas.Person,
) -> list[Refusal]:
    """Start saving each of `guides`, of the batch `batch_id`, and answer those refused."""
    permits = asyncio.Semaphore(_CONCURRENCY)

    async def start(guide: models.BatchGuide) -> Refusal | None:
        async with permits:
            return await _convert_one(
                database, saving_service, batch_id, guide, converted_by
            )

    outcomes = await asyncio.gather(*(start(guide) for guide in guides))
    return [refusal for refusal in outcomes if refusal is not None]


async def _convert_one(
    database: pymongo.asynchronous.database.AsyncDatabase,
    saving_service: service.SavingService,
    batch_id: guidance_ids.FileId,
    guide: models.BatchGuide,
    converted_by: guidance_schemas.Person,
) -> Refusal | None:
    details: dict[str, Any] = {
        "source": guidance_schemas.Source(
            uploadId=guide.upload_id, fileId=guide.file_id, filename=guide.file
        ),
        "metadata": dict(guide.metadata),
        "title": guide.title,
        "versionNumber": guide.version_number,
        "sourceLink": guide.source_link,
        "createdBy": converted_by,
    }

    try:
        if guide.replaces is not None:
            await saving_service.save_version(
                guide.replaces.document_id,
                guidance_schemas.NewVersion(
                    **details, replacesVersionId=guide.replaces.version_id
                ),
                batch_id=batch_id,
            )

            return None

        if await _made_since(database, guide):
            return Refusal(
                guide.file_id,
                RefusalReason.GUIDE_CHANGED,
                "The hub has a guide with this source link now",
            )

        await saving_service.save_guide(
            guidance_schemas.NewDocument(**details), batch_id=batch_id
        )
    except errors.SaveRefusedError as refused:
        reason = _REASONS.get(type(refused), RefusalReason.UNEXPECTED)
        return Refusal(guide.file_id, reason, str(refused))

    return None


async def _made_since(
    database: pymongo.asynchronous.database.AsyncDatabase, guide: models.BatchGuide
) -> bool:
    """Whether a guide with a new guide's source link has been made since they were
    matched, other than from this document."""
    link = source_links.checked(guide.source_link).canonical_link
    known = await records.guides_known_by(database, [link])
    if link not in known:
        return False

    holder = await records.find(database, known[link])
    return holder is not None and holder.upload_id != guide.upload_id
