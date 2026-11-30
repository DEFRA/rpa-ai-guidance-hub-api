"""Where a guide's link to a document goes now: to the document, as written, or to
the guide in the hub that came from that document, as the guide's content shows it
(`linked_guides`)."""

from __future__ import annotations

import dataclasses
import enum
from typing import TYPE_CHECKING

from app.guidance import guide_links, ids, records

if TYPE_CHECKING:
    import pymongo.asynchronous.database


class NoSuchLinkError(LookupError):
    """The guide's latest version has no such link to a document."""


class Because(enum.StrEnum):
    """Why a link goes to a guide in the hub."""

    SOURCE_LINK = "source-link"


@dataclasses.dataclass(frozen=True)
class LinkedGuide:
    id: ids.DocumentId
    title: str | None
    because: Because


@dataclasses.dataclass(frozen=True)
class LinkNow:
    """A link, and the guide it goes to instead of its document, if any."""

    link: guide_links.GuideLink
    goes_to: LinkedGuide | None


async def find(
    database: pymongo.asynchronous.database.AsyncDatabase,
    guide_id: ids.DocumentId,
    link_id: str,
) -> LinkNow:
    """The guide's link `link_id`, and where it goes now.

    Raises:
        NoSuchLinkError: if the guide's latest version has no such link.
    """
    link = await guide_links.find(database, guide_id, link_id)
    if link is None:
        message = f"Guide {guide_id} has no link {link_id}"
        raise NoSuchLinkError(message)

    known = await records.guides_known_by(database, [link.canonical_link])
    target = known.get(link.canonical_link)
    if target is None:
        return LinkNow(link, None)

    latest = await records.latest_version(database, target)
    title = None if latest is None else latest.title
    return LinkNow(link, LinkedGuide(target, title, Because.SOURCE_LINK))
