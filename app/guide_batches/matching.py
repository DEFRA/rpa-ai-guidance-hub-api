"""Whether each guide of a batch is new to the hub, or a new version of a guide there.

A guide is matched by the id the manifest gives, else by its source link, which the hub
knows a guide by in any of its versions (`records.guides_known_by`).
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from app.guidance import ids as guidance_ids
from app.guidance import models as guidance_models
from app.guidance import records, source_links
from app.guide_batches import models

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pymongo.asynchronous.database

    from app.guide_batches import manifest


async def matched(
    database: pymongo.asynchronous.database.AsyncDatabase,
    listed: Sequence[manifest.GuideDetails],
) -> tuple[list[models.BatchGuide], list[models.Problem]]:
    """Each guide listed, with the version it replaces, and those that cannot be
    matched."""
    links = [source_links.checked(guide.source_link).canonical_link for guide in listed]
    known = await records.guides_known_by(database, links)
    targets = [
        guide.guide_id or known.get(link)
        for guide, link in zip(listed, links, strict=True)
    ]

    latest = await _latest(database, [each for each in targets if each is not None])

    guides: list[models.BatchGuide] = []
    problems: list[models.Problem] = []
    seen: set[str | guidance_ids.DocumentId] = set()

    for guide, link, target in zip(listed, links, targets, strict=True):
        if target is not None and target not in latest:
            problems.append(
                models.Problem(
                    models.ProblemCode.UNKNOWN_GUIDE,
                    f"The hub has no guide {target}",
                    guide.file,
                    "guideId",
                )
            )
            continue

        if link in seen or target in seen:
            problems.append(
                models.Problem(
                    models.ProblemCode.DUPLICATE_GUIDE,
                    "Another document in the manifest is for the same guide",
                    guide.file,
                    "sourceLink" if link in seen else "guideId",
                )
            )
            continue

        seen.add(link)
        if target is not None:
            seen.add(target)

        guides.append(_batch_guide(guide, latest[target] if target else None))

    return guides, problems


async def _latest(
    database: pymongo.asynchronous.database.AsyncDatabase,
    document_ids: Sequence[guidance_ids.DocumentId],
) -> dict[guidance_ids.DocumentId, guidance_models.Version]:
    """The latest version of each guide there is: a version can be recorded for a guide
    that is not, when its save stopped part way."""
    there = await records.existing(database, document_ids)
    return await records.latest_versions_of(database, list(there))


def _batch_guide(
    guide: manifest.GuideDetails, latest: guidance_models.Version | None
) -> models.BatchGuide:
    return models.BatchGuide(
        file=guide.file,
        # Named as cdp-uploader names an upload and its file, so that the document can
        # be stored, staged and saved as one it delivered.
        upload_id=guidance_ids.UploadId(str(uuid.uuid4())),
        file_id=guidance_ids.FileId(str(uuid.uuid4())),
        version_number=guide.version_number,
        source_link=guide.source_link,
        metadata=guide.metadata,
        title=guide.title,
        replaces=(
            None
            if latest is None
            else models.ReplacedVersion(
                document_id=latest.document_id,
                version_id=latest.id,
                title=latest.title,
                version_number=latest.version_number,
            )
        ),
    )
