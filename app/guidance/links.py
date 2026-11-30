"""Where a guide's link to a document or a folder goes now: to the guide in the hub a
maintainer chose for it (`link_choices`), while that guide is in the hub; else to the
guide one of whose versions came from its document (`records.guides_known_by`); else
where it is written to. The guide's content (`linked_guides`), its list of links and
each link's page all take it from `destinations`."""

from __future__ import annotations

import dataclasses
import enum
from typing import TYPE_CHECKING, Protocol

from app.guidance import (
    guide_links,
    ids,
    link_choices,
    link_targets,
    linked_guides,
    records,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pymongo.asynchronous.database


class NoSuchLinkError(LookupError):
    """The guide's latest version has no such link to a document or a folder."""


class Because(enum.StrEnum):
    """Why a link goes to a guide in the hub."""

    SOURCE_LINK = "source-link"
    CHOICE = "choice"


class _Link(Protocol):
    """A link to a document or a folder, as read from a guide or from its record."""

    @property
    def canonical_link(self) -> str: ...
    @property
    def kind(self) -> link_targets.Kind: ...
    @property
    def text(self) -> str: ...
    @property
    def picture(self) -> str | None: ...


@dataclasses.dataclass(frozen=True)
class Destination:
    """The guide in the hub a link goes to, and why."""

    guide_id: ids.DocumentId
    because: Because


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
    gives it: the page of the guide it goes to, or the link as written."""
    found = await guide_links.links_of(database, guide_id)
    going = await destinations(database, found)

    return [
        ListedLink(
            link,
            link.source_link
            if destination is None
            else linked_guides.page_of(destination.guide_id),
        )
        for link, destination in zip(found, going, strict=True)
    ]


async def destinations(
    database: pymongo.asynchronous.database.AsyncDatabase, links: Sequence[_Link]
) -> list[Destination | None]:
    """Where each of `links` goes in the hub, in the same order; None for one that goes
    where it is written to. A few queries, whatever the number of links."""
    targets = [
        link_choices.Target(
            link.canonical_link,
            guide_links.meaning_of(link.kind, link.text, link.picture),
        )
        for link in links
    ]
    choices = await link_choices.of(database, set(targets))
    chosen = sorted({choice.guide_id for choice in choices.values()})
    in_hub = await records.existing(database, chosen) if chosen else set()
    known = await records.guides_known_by(
        database, {link.canonical_link for link in links}
    )

    return [
        _destination(choices.get(target), in_hub, known.get(link.canonical_link))
        for link, target in zip(links, targets, strict=True)
    ]


def _destination(
    choice: link_choices.Choice | None,
    in_hub: set[ids.DocumentId],
    known: ids.DocumentId | None,
) -> Destination | None:
    """A choice of a guide still in the hub first, then the guide one of whose
    versions came from the link's document."""
    if choice is not None and choice.guide_id in in_hub:
        return Destination(choice.guide_id, Because.CHOICE)
    if known is not None:
        return Destination(known, Because.SOURCE_LINK)
    return None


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
    """The guide the link goes to, if any, with its title."""
    (destination,) = await destinations(database, [link])
    if destination is None:
        return None

    latest = await records.latest_version(database, destination.guide_id)
    title = None if latest is None else latest.title
    return LinkedGuide(destination.guide_id, title, destination.because)
