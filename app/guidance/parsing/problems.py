"""What a parse found wrong with a guide, and where.

Every problem is collected before any is raised, so a maintainer fixes them all in
one go rather than one per upload.
"""

from __future__ import annotations

import collections
import dataclasses
import enum
from collections.abc import Mapping
from typing import Any

from app.guidance.parsing import images, models


class ProblemCode(enum.StrEnum):
    UNSUPPORTED_PICTURE = "unsupported_picture"


class Severity(enum.StrEnum):
    ERROR = "error"
    WARNING = "warning"


@dataclasses.dataclass(frozen=True)
class Location:
    section_number: str
    section_heading: str
    excerpt: str | None = None
    # How many times the problem is in this section.
    count: int = 1

    def to_document(self) -> dict[str, Any]:
        return {
            "section_number": self.section_number,
            "section_heading": self.section_heading,
            "excerpt": self.excerpt,
            "count": self.count,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Location:
        return cls(
            section_number=document["section_number"],
            section_heading=document["section_heading"],
            excerpt=document.get("excerpt"),
            count=document.get("count", 1),
        )


@dataclasses.dataclass(frozen=True)
class Problem:
    code: ProblemCode
    severity: Severity
    locations: tuple[Location, ...] = ()
    details: Mapping[str, str | int] = dataclasses.field(default_factory=dict)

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


# "image/jpg" is not a registered type, but some tools label a JPEG with it.
_SUPPORTED_CONTENT_TYPES = images.SUPPORTED_MEDIA_TYPES | {"image/jpg"}

_UNKNOWN_FORMAT = "unknown"

_FIX = "Save each picture as a PNG or JPEG and insert it again."


def unsupported_pictures(sections: list[models.MarkdownSection]) -> list[Problem]:
    """One problem for each unsupported format, with how many each section has of it.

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
    """The format of a picture the hub cannot show, or None for one it can.

    The name and the content type must both be supported: a picture is served by its
    name, and a content type that disagrees means it may not be what its name says.
    """
    content_type = image.content_type.lower()
    typed_supported = content_type in _SUPPORTED_CONTENT_TYPES
    named_supported = images.supported_media_type(image.name) is not None

    if typed_supported and named_supported:
        return None

    if content_type.startswith("image/") and not typed_supported:
        subtype = content_type.removeprefix("image/")
        return subtype.removeprefix("x-").removesuffix("+xml")

    if not named_supported:
        return image.name.rpartition(".")[2].lower() or _UNKNOWN_FORMAT

    return _UNKNOWN_FORMAT


def _locations(sections: list[models.MarkdownSection]) -> tuple[Location, ...]:
    """Each section once, in order, counting how often it is in `sections`."""
    counts = collections.Counter(id(section) for section in sections)

    return tuple(
        Location(
            section_number=section.number,
            section_heading=section.heading,
            count=counts[id(section)],
        )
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
    # Worded for unsupported pictures, the only problem there is yet. The UI shows this
    # until it words problems itself from their codes.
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
