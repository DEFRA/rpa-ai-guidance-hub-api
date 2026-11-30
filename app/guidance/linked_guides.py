"""A guide's links to documents and folders, each pointed at the page of the guide in
the hub it goes to, if any (`links.destinations`): a maintainer's choice for it, or the
guide one of whose versions came from its document. Only its address changes, to the
hub's page for the guide, which shows its latest version; its words and the rest of
the guide stay as written.

Each link is changed in turn, where it is written as the Word converter writes it
(`link_destinations.written`: bare, or in angle brackets where bare would be
misread), as two links to one folder can go to two guides. The same text written
otherwise before it would be taken for it: in code, which the converter does not
write, or in escaped brackets (`\\[words\\](address)`), which it writes only where an
author typed brackets.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from app.guidance import guide_links, link_targets, reading
from app.guidance.parsing import link_destinations

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.guidance import ids


@dataclasses.dataclass(frozen=True)
class DocumentLink:
    """A link in a guide to a document or a folder: where it goes, as written, its
    canonical link and kind, its words, and the picture it holds, if any."""

    destination: str
    canonical_link: str
    kind: link_targets.Kind
    text: str
    picture: str | None


def document_links(markdown: str) -> list[DocumentLink]:
    """The guide's links to documents and folders, in order."""
    found: list[DocumentLink] = []
    for link in reading.links_of(markdown):
        target = link_targets.target_of(link.destination)
        if target.kind in guide_links.KEPT:
            found.append(
                DocumentLink(
                    link.destination,
                    str(target.canonical_link),
                    target.kind,
                    link.text,
                    link.picture,
                )
            )
    return found


def pointed_at(
    markdown: str,
    links: Sequence[DocumentLink],
    guides: Sequence[ids.DocumentId | None],
) -> str:
    """`markdown`, with each of its `links` pointed at the page of its guide in
    `guides`, in the same order; one with None left as it is."""
    parts: list[str] = []
    at = 0
    for link, guide in zip(links, guides, strict=True):
        written = f"]({link_destinations.written(link.destination)})"
        found = markdown.find(written, at)
        if found < 0:
            continue

        end = found + len(written)
        replaced = (
            written
            if guide is None
            else f"]({link_destinations.written(page_of(guide))})"
        )
        parts += [markdown[at:found], replaced]
        at = end

    return "".join([*parts, markdown[at:]])


def page_of(guide_id: ids.DocumentId) -> str:
    """The hub's page for a guide, which shows its latest version."""
    return f"/guides/{guide_id}"
