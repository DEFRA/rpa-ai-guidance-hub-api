"""What a parse found wrong with a guide, and where.

A problem is generic so that each new check adds a code rather than a shape: `code`
says what is wrong, `details` holds what only that code has, and `locations` says
where in the guide to look. An `ERROR` fails the upload; a `WARNING` would be stored
on a parse that succeeds.

Every problem is collected before any is raised, so a maintainer fixes them all in
one go rather than one per upload.
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.guidance.parsing import models


class ProblemCode(enum.StrEnum):
    # A picture in a format browsers cannot show: EMF or WMF.
    UNSUPPORTED_PICTURE = "unsupported_picture"


class Severity(enum.StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Location:
    """Where in the guide a problem is: the section, and the text if there is any."""

    section_number: str
    section_heading: str
    excerpt: str | None = None

    def to_document(self) -> dict[str, Any]:
        return {
            "section_number": self.section_number,
            "section_heading": self.section_heading,
            "excerpt": self.excerpt,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Location:
        return cls(
            section_number=document["section_number"],
            section_heading=document["section_heading"],
            excerpt=document.get("excerpt"),
        )


@dataclass(frozen=True)
class Problem:
    code: ProblemCode
    severity: Severity
    locations: tuple[Location, ...] = ()
    details: Mapping[str, str | int] = field(default_factory=dict)

    def to_document(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "severity": self.severity.value,
            "locations": [location.to_document() for location in self.locations],
            "details": dict(self.details),
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Problem:
        return cls(
            code=ProblemCode(document["code"]),
            severity=Severity(document["severity"]),
            locations=tuple(
                Location.from_document(location)
                for location in document.get("locations", [])
            ),
            details=document.get("details", {}),
        )


# Word's content types for a metafile, with the extension as a fallback for a package
# that labels its parts loosely.
_UNSUPPORTED_FORMATS = {
    "emf": ("image/x-emf", "image/emf"),
    "wmf": ("image/x-wmf", "image/wmf"),
}

_FIX = "Save each picture as a PNG or JPEG and insert it again."


def unsupported_pictures(sections: list[models.MarkdownSection]) -> list[Problem]:
    """One problem for each unsupported format the guide's pictures are in.

    Only the pictures a section kept are looked at: one in a block dropped ahead of
    the first heading, such as a cover logo, is never shown, so it is no problem.
    """
    found: dict[str, list[models.MarkdownSection]] = {}

    for section in sections:
        for image in section.images:
            picture_format = _unsupported_format(image)
            if picture_format:
                found.setdefault(picture_format, []).append(section)

    return [
        Problem(
            code=ProblemCode.UNSUPPORTED_PICTURE,
            severity=Severity.ERROR,
            locations=_locations(in_sections),
            details={"format": picture_format, "count": len(in_sections)},
        )
        for picture_format, in_sections in found.items()
    ]


def _unsupported_format(image: models.Image) -> str | None:
    extension = image.name.rpartition(".")[2].lower()

    for picture_format, content_types in _UNSUPPORTED_FORMATS.items():
        if image.content_type.lower() in content_types or extension == picture_format:
            return picture_format

    return None


def _locations(sections: list[models.MarkdownSection]) -> tuple[Location, ...]:
    """Each section once, in document order, however many pictures it holds."""
    return tuple(
        Location(section_number=section.number, section_heading=section.heading)
        for section in _unique(sections)
    )


def _unique(sections: list[models.MarkdownSection]) -> list[models.MarkdownSection]:
    # By identity: a section is not hashable, and two can share a heading.
    seen: set[int] = set()
    unique = []

    for section in sections:
        if id(section) not in seen:
            seen.add(id(section))
            unique.append(section)

    return unique


def errors_in(problems: list[Problem]) -> list[Problem]:
    return [problem for problem in problems if problem.severity is Severity.ERROR]


def summary(problems: list[Problem]) -> str:
    """The problems in plain English, for a maintainer to act on.

    Written for unsupported pictures, the only problem there is yet. The UI is to say
    this itself from the codes; until it does, this is what it shows.
    """
    lines = ["The guide has pictures in a format the hub cannot show."]

    for problem in problems:
        count = int(problem.details.get("count", 0))
        picture_format = str(problem.details.get("format", "")).upper()
        pictures = "picture" if count == 1 else "pictures"
        places = ", ".join(
            f"{location.section_number} {location.section_heading}"
            for location in problem.locations
        )
        lines.append(f"{count} {picture_format} {pictures}, in {places}.")

    lines.append(_FIX)
    return " ".join(lines)
