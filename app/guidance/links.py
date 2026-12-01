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
    from collections.abc import Mapping, Sequence

    import pymongo.asynchronous.database


class NoSuchLinkError(LookupError):
    """The guide's latest version has no such link to a document or a folder."""


class NoSuchGuideError(LookupError):
    """The guide chosen for a link is not in the hub."""


class MatchedLinkError(ValueError):
    """A guide in the hub came from the link's document, and no maintainer has chosen
    another for it: that cannot be overridden."""


class NoChoiceError(LookupError):
    """No guide is chosen for the link."""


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
    """A link, the guide it goes to instead of its document, if any, the guide one of
    whose versions came from its document, whether or not it goes there, and how far a
    choice for it would reach."""

    link: guide_links.GuideLink
    goes_to: LinkedGuide | None
    matched: LinkedGuide | None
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
            else linked_guides.page_of(destination.guide_id, link.id),
        )
        for link, destination in zip(found, going, strict=True)
    ]


async def destinations(
    database: pymongo.asynchronous.database.AsyncDatabase, links: Sequence[_Link]
) -> list[Destination | None]:
    """Where each of `links` goes in the hub, in the same order; None for one that goes
    where it is written to. A few queries, whatever the number of links."""
    going, _ = await _resolved(database, links)
    return going


async def _resolved(
    database: pymongo.asynchronous.database.AsyncDatabase, links: Sequence[_Link]
) -> tuple[list[Destination | None], Mapping[str, ids.DocumentId]]:
    """`destinations`, and the guide that came from each link's document, by its
    canonical link."""
    targets = [_target(link) for link in links]
    choices = await link_choices.of(database, set(targets))
    chosen = sorted({choice.guide_id for choice in choices.values()})
    in_hub = await records.existing(database, chosen) if chosen else set()
    known = await records.guides_known_by(
        database, {link.canonical_link for link in links}
    )

    return [
        _destination(choices.get(target), in_hub, known.get(link.canonical_link))
        for link, target in zip(links, targets, strict=True)
    ], known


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
    return await _now(database, await _latest_link(database, guide_id, link_id))


async def choose(
    database: pymongo.asynchronous.database.AsyncDatabase,
    guide_id: ids.DocumentId,
    link_id: str,
    chosen: ids.DocumentId,
) -> LinkNow:
    """Send the link, and every other link to its target, to `chosen`.

    Raises:
        NoSuchLinkError: if the guide's latest version has no such link.
        NoSuchGuideError: if `chosen` is not in the hub.
        MatchedLinkError: if a guide came from the link's document, and no guide is
            chosen for it yet.
    """
    link = await _latest_link(database, guide_id, link_id)

    if not await records.existing(database, [chosen]):
        message = f"No guide {chosen}"
        raise NoSuchGuideError(message)

    target = _target(link)
    if target not in await link_choices.of(database, [target]) and (
        link.canonical_link
        in await records.guides_known_by(database, [link.canonical_link])
    ):
        message = "A guide in the hub came from this link's document"
        raise MatchedLinkError(message)

    await link_choices.choose(database, target, chosen)
    return await _now(database, link)


async def remove_choice(
    database: pymongo.asynchronous.database.AsyncDatabase,
    guide_id: ids.DocumentId,
    link_id: str,
) -> LinkNow:
    """Send the link, and every other link to its target, where it went before a guide
    was chosen for it.

    Raises:
        NoSuchLinkError: if the guide's latest version has no such link.
        NoChoiceError: if no guide is chosen for it.
    """
    link = await _latest_link(database, guide_id, link_id)
    if not await link_choices.remove(database, _target(link)):
        message = "No guide is chosen for this link"
        raise NoChoiceError(message)

    return await _now(database, link)


async def _latest_link(
    database: pymongo.asynchronous.database.AsyncDatabase,
    guide_id: ids.DocumentId,
    link_id: str,
) -> guide_links.GuideLink:
    """The guide's link `link_id`, of its latest version.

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
    return link


async def _now(
    database: pymongo.asynchronous.database.AsyncDatabase, link: guide_links.GuideLink
) -> LinkNow:
    alike = await guide_links.alike(database, link)
    reach = Reach(len(alike), len({each.guide_id for each in alike}))

    (destination,), known = await _resolved(database, [link])
    matched = known.get(link.canonical_link)
    match = Destination(matched, Because.SOURCE_LINK) if matched else None
    goes_to = await _named(database, destination)

    return LinkNow(
        link,
        goes_to,
        goes_to if match == destination else await _named(database, match),
        reach,
    )


def _target(link: _Link) -> link_choices.Target:
    return link_choices.Target(
        link.canonical_link, guide_links.meaning_of(link.kind, link.text, link.picture)
    )


async def _named(
    database: pymongo.asynchronous.database.AsyncDatabase,
    destination: Destination | None,
) -> LinkedGuide | None:
    """The guide a link goes to, if any, with its title."""
    if destination is None:
        return None

    latest = await records.latest_version(database, destination.guide_id)
    title = None if latest is None else latest.title
    return LinkedGuide(destination.guide_id, title, destination.because)
