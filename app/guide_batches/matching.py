"""Whether each guide of a batch is new to the hub, or a new version of a guide there.

A guide is matched by the id the manifest gives, else by its source link, which the hub
knows a guide by in any of its versions (`records.guides_known_by`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.guidance import ids as guidance_ids
from app.guidance import models as guidance_models
from app.guidance import records, source_links
from app.guide_batches import models

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    import pymongo.asynchronous.database

    from app.guidance.documents.staging import store as staging_store
    from app.guide_batches import manifest


async def _latest_versions_of_existing(
    database: pymongo.asynchronous.database.AsyncDatabase,
    document_ids: Sequence[guidance_ids.DocumentId],
) -> dict[guidance_ids.DocumentId, guidance_models.Version]:
    """The latest version of each guide there is: a version can be recorded for a guide
    that is not, when its save stopped part way."""
    existing = await records.existing(database, document_ids)

    return await records.latest_versions_of(database, list(existing))


def _problem_in_match(
    guide: manifest.GuideDetails,
    link: str,
    target: guidance_ids.DocumentId | None,
    latest: Mapping[guidance_ids.DocumentId, guidance_models.Version],
    seen: Collection[str | guidance_ids.DocumentId],
) -> models.Problem | None:
    if target is not None and target not in latest:
        return models.Problem(
            models.ProblemCode.UNKNOWN_GUIDE,
            f"The hub has no guide {target}",
            guide.file,
            "guideId",
        )

    if link in seen or target in seen:
        return models.Problem(
            models.ProblemCode.DUPLICATE_GUIDE,
            "Another document in the manifest is for the same guide",
            guide.file,
            "sourceLink" if link in seen else "guideId",
        )

    return None


def _problem_in_claim(
    guide: manifest.GuideDetails,
    link: str,
    target: guidance_ids.DocumentId | None,
    claimed: Collection[str],
) -> models.Problem | None:
    """A new guide that is already being made from another batch. Once it is made, the
    document is matched with it instead."""
    if target is not None or link not in claimed:
        return None

    return models.Problem(
        models.ProblemCode.DUPLICATE_GUIDE,
        "Another batch is converting a guide with this source link: upload the zip file "
        "again once it has finished",
        guide.file,
        "sourceLink",
    )


def _to_replaced_version(
    latest: guidance_models.Version | None,
) -> models.ReplacedVersion | None:
    if latest is None:
        return None

    return models.ReplacedVersion(
        document_id=latest.document_id,
        version_id=latest.id,
        title=latest.title,
        version_number=latest.version_number,
    )


def _to_batch_guide(
    guide: manifest.GuideDetails, latest: guidance_models.Version | None
) -> models.BatchGuide:
    return models.BatchGuide(
        file=guide.file,
        # Of its own, as cdp-uploader names only the zip file, so that the document can
        # be stored, staged and saved as one it delivered.
        upload_id=guidance_ids.new_upload_id(),
        file_id=guidance_ids.new_file_id(),
        version_number=guide.version_number,
        source_link=guide.source_link,
        metadata=guide.metadata,
        title=guide.title,
        replaces=_to_replaced_version(latest),
    )


async def match_guides(
    database: pymongo.asynchronous.database.AsyncDatabase,
    staging: staging_store.StagingStore,
    listed: Sequence[manifest.GuideDetails],
) -> tuple[list[models.BatchGuide], list[models.Problem]]:
    """Each guide listed, with the version it replaces, and those that cannot be
    matched."""
    links = [source_links.checked(guide.source_link).canonical_link for guide in listed]

    # Read before the hub's guides, so that a guide made between the two is matched.
    claimed = await staging.claimed_links(links)
    known = await records.guides_known_by(database, links)
    targets = [
        guide.guide_id or known.get(link)
        for guide, link in zip(listed, links, strict=True)
    ]

    latest = await _latest_versions_of_existing(
        database, [target for target in targets if target is not None]
    )

    guides: list[models.BatchGuide] = []
    problems: list[models.Problem] = []
    seen: set[str | guidance_ids.DocumentId] = set()

    # Two guides can have one link, but then only their ids tell them apart: every guide
    # with the link must give its own.
    links_without_id = {
        link
        for guide, link in zip(listed, links, strict=True)
        if guide.guide_id is None
    }

    for guide, link, target in zip(listed, links, targets, strict=True):
        problem = _problem_in_match(
            guide, link, target, latest, seen
        ) or _problem_in_claim(guide, link, target, claimed)

        if problem is not None:
            problems.append(problem)
            continue

        if link in links_without_id:
            seen.add(link)

        if target is not None:
            seen.add(target)

        guides.append(_to_batch_guide(guide, latest[target] if target else None))

    return guides, problems
