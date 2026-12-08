"""The guides that maintainers chose for links, one record for each link target: a Word
document, by its canonical link, or a folder, by its canonical link and the words that
name a guide in it (`guide_links.meaning_of`), as a folder holds many guides.

A choice is the same for every link to its target, in every guide, now and later.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from app.common import mongo_timeouts
from app.guidance import ids

if TYPE_CHECKING:
    from collections.abc import Collection

    import pymongo.asynchronous.database

LINK_CHOICES = "link_choices"

_CANONICAL_LINK = "canonicalLink"
_MEANING = "meaning"
_GUIDE_ID = "guideId"


@dataclasses.dataclass(frozen=True)
class Target:
    """What links a choice is for: those with this canonical link and, for a folder,
    these words (None for a document)."""

    canonical_link: str
    meaning: str | None


@dataclasses.dataclass(frozen=True)
class Choice:
    target: Target
    guide_id: ids.DocumentId

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Choice:
        return cls(Target(record[_CANONICAL_LINK], record[_MEANING]), record[_GUIDE_ID])


async def ensure_indexes(database: pymongo.asynchronous.database.AsyncDatabase) -> None:
    """One choice for each target."""
    await database[LINK_CHOICES].create_index(
        [(_CANONICAL_LINK, 1), (_MEANING, 1)], unique=True
    )


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def choose(
    database: pymongo.asynchronous.database.AsyncDatabase,
    target: Target,
    guide_id: ids.DocumentId,
) -> None:
    """Send every link to `target` to `guide_id`, in place of any choice before."""
    await database[LINK_CHOICES].replace_one(
        _filter(target),
        {**_filter(target), _GUIDE_ID: guide_id},
        upsert=True,
    )


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def remove(
    database: pymongo.asynchronous.database.AsyncDatabase, target: Target
) -> bool:
    """Remove the choice for `target`; whether there was one."""
    removed = await database[LINK_CHOICES].delete_one(_filter(target))
    return removed.deleted_count == 1


@mongo_timeouts.mongo(mongo_timeouts.FAST)
async def of(
    database: pymongo.asynchronous.database.AsyncDatabase,
    targets: Collection[Target],
) -> dict[Target, Choice]:
    """The choices for any of `targets`, by target, in one query."""
    if not targets:
        return {}

    cursor = database[LINK_CHOICES].find(
        {
            _CANONICAL_LINK: {
                "$in": sorted({target.canonical_link for target in targets})
            }
        }
    )
    found = [Choice.from_record(record) async for record in cursor]
    return {choice.target: choice for choice in found if choice.target in targets}


def _filter(target: Target) -> dict[str, Any]:
    return {_CANONICAL_LINK: target.canonical_link, _MEANING: target.meaning}
