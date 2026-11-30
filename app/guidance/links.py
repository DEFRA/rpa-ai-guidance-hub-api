"""Where a guide's link to a document or a folder goes now: where it is written to, or
to the guide in the hub that came from that document, as the guide's content shows it
(`linked_guides`)."""

from __future__ import annotations

import dataclasses
import enum
from typing import TYPE_CHECKING

from app.guidance import guide_links, ids, linked_guides, records

if TYPE_CHECKING:
    import pymongo.asynchronous.database


class NoSuchLinkError(LookupError):
    """The guide's latest version has no such link to a document or a folder."""


class Because(enum.StrEnum):
    """Why a link goes to a guide in the hub."""

    SOURCE_LINK = "source-link"


@dataclasses.dataclass(frozen=True)
class LinkedGuide:
    id: ids.DocumentId
    title: str | None
    because: Because


@dataclasses.dataclass(frozen=True)
class Reach:
    """How many links, in how many guides, a choice for one of them changes
    (`guide_links.alike`)."""

    links: int
    guides: int


@dataclasses.dataclass(frozen=True)
class LinkNow:
    """A link, the guide it goes to instead of its document, if any, and how far a
    choice for it would reach."""

    link: guide_links.GuideLink
    goes_to: LinkedGuide | None
    reach: Reach


@dataclasses.dataclass(frozen=True)
class ListedLink:
    """A link, and the address the guide's content gives it."""

    link: guide_links.GuideLink
    href: str


async def listed(
    database: pymongo.asynchronous.database.AsyncDatabase, guide_id: ids.DocumentId
) -> list[ListedLink]:
    """The guide's links to documents and folders, each with the address its content
    gives it: the guide's page that came from the link's document (`linked_guides`),
    or the link as written."""
    found = await guide_links.links_of(database, guide_id)
    known = await records.guides_known_by(
        database, {link.canonical_link for link in found}
    )

    return [
        ListedLink(
            link,
            linked_guides.page_of(known[link.canonical_link])
            if link.canonical_link in known
            else link.source_link,
        )
        for link in found
    ]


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
    # The links kept lag a new version until its save keeps its own, or for good
    # when that fails: a link of the version before is not the latest's.
    latest = await records.latest_version(database, guide_id)
    if link is None or latest is None or latest.id != link.version_id:
        message = f"Guide {guide_id} has no link {link_id}"
        raise NoSuchLinkError(message)

    alike = await guide_links.alike(database, link)
    reach = Reach(len(alike), len({each.guide_id for each in alike}))

    return LinkNow(link, await _linked_guide(database, link), reach)


async def _linked_guide(
    database: pymongo.asynchronous.database.AsyncDatabase,
    link: guide_links.GuideLink,
) -> LinkedGuide | None:
    """The guide that came from the link's document, if any."""
    known = await records.guides_known_by(database, [link.canonical_link])
    target = known.get(link.canonical_link)
    if target is None:
        return None

    latest = await records.latest_version(database, target)
    title = None if latest is None else latest.title
    return LinkedGuide(target, title, Because.SOURCE_LINK)
