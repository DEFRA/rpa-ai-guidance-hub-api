"""The `manifest.json` of a batch: each guide's document, and the details the upload
screens would ask for.

    {"defaults": {"owner": "..."}, "guides": [{"file": "Claims.docx", ...}]}

`defaults` gives the details that guides share, and each guide can override them. The
details are checked here as the UI checks them on its screens, as the API keeps a guide's
metadata uninterpreted.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Annotated, Any, TypedDict

import pydantic
import pydantic_core

from app.guidance import ids as guidance_ids
from app.guidance import models as guidance_models
from app.guidance import schemas as guidance_schemas
from app.guide_batches import models
from app.reference import service as reference_service

_MAX_TITLE_LENGTH = 200
_MAX_GOAL_LENGTH = 200
_MAX_REQUIREMENTS_LENGTH = 1000
_MAX_FILE_LENGTH = 400
_MAX_LINK_LENGTH = 4000
_MAX_OWNER_LENGTH = 254
_MAX_VERSION_NUMBER_LENGTH = 20
_MAX_CHOSEN = 100
_MAX_SHOWN_LENGTH = 200
_EMAIL = re.compile(r"[^@\s]+@[^@\s.]+(\.[^@\s.]+)+")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")
_VALUE_ERROR = "Value error, "

NAME = "manifest.json"
MAX_GUIDES = 100
MAX_PROBLEMS = 1000


def shorten(text: str) -> str:
    """`text` as a problem shows it."""
    if len(text) <= _MAX_SHOWN_LENGTH:
        return text

    return f"{text[: _MAX_SHOWN_LENGTH - 1]}…"


def _validate_email(owner: str) -> str:
    if not _EMAIL.fullmatch(owner):
        message = "must be an email address"
        raise ValueError(message)

    return owner


def _validate_sha256(digest: str) -> str:
    if not _SHA256.fullmatch(digest):
        message = "must be a SHA-256 hash, as 64 hexadecimal digits"
        raise ValueError(message)

    return digest


def _validate_against_reference_data(
    reference_type: reference_service.ReferenceType, *others: str
) -> pydantic.AfterValidator:
    """Refuse a value that the reference data does not have, or that is repeated."""

    def check(chosen: list[str]) -> list[str]:
        unknown = [
            value
            for value in reference_service.unknown_values(reference_type, chosen)
            if value not in others
        ]

        if unknown:
            allowed = [*reference_service.labels(reference_type), *others]
            given = shorten(", ".join(unknown))
            message = f"{given} is not one of: {', '.join(allowed)}"
            raise ValueError(message)

        if len(set(chosen)) < len(chosen):
            message = "must not have the same value twice"
            raise ValueError(message)

        return chosen

    return pydantic.AfterValidator(check)


def _manifest_problem(message: str, field: str | None = None) -> models.Problem:
    return models.Problem(
        models.ProblemCode.INVALID_MANIFEST, message, file=NAME, field=field
    )


_STRICT = pydantic.ConfigDict(extra="forbid", str_strip_whitespace=True)

_Chosen = Annotated[list[str], pydantic.Field(min_length=1, max_length=_MAX_CHOSEN)]
_VersionNumber = Annotated[
    guidance_schemas.VersionNumber,
    pydantic.Field(max_length=_MAX_VERSION_NUMBER_LENGTH),
]
_Schemes = Annotated[
    _Chosen,
    _validate_against_reference_data("schemes", guidance_models.NOT_SCHEME_SPECIFIC),
]
_Owner = Annotated[
    str,
    pydantic.Field(max_length=_MAX_OWNER_LENGTH),
    pydantic.AfterValidator(_validate_email),
]
_Goal = Annotated[str, pydantic.Field(min_length=1, max_length=_MAX_GOAL_LENGTH)]
_Requirements = Annotated[
    str, pydantic.Field(min_length=1, max_length=_MAX_REQUIREMENTS_LENGTH)
]
_Systems = Annotated[_Chosen, _validate_against_reference_data("systems")]
_Audience = Annotated[_Chosen, _validate_against_reference_data("audience")]


class _Defaults(TypedDict, total=False):
    __pydantic_config__ = _STRICT  # type: ignore[misc]

    version_number: Annotated[_VersionNumber, pydantic.Field(alias="versionNumber")]
    schemes: _Schemes
    owner: _Owner
    goal: _Goal
    requirements: _Requirements
    systems: _Systems
    audience: _Audience


_DEFAULTS = pydantic.TypeAdapter(_Defaults)


class _Manifest(pydantic.BaseModel):
    model_config = _STRICT

    defaults: dict[str, Any] = pydantic.Field(default_factory=dict)
    guides: Annotated[list[Any], pydantic.Field(min_length=1, max_length=MAX_GUIDES)]


class GuideDetails(pydantic.BaseModel):
    """What the manifest says of one guide, over its defaults."""

    model_config = _STRICT

    file: Annotated[str, pydantic.Field(min_length=1, max_length=_MAX_FILE_LENGTH)]
    title: Annotated[
        guidance_schemas.Title | None,
        pydantic.Field(alias="guideTitle", max_length=_MAX_TITLE_LENGTH),
    ] = None
    version_number: _VersionNumber = pydantic.Field(alias="versionNumber")
    source_link: Annotated[
        guidance_schemas.SourceLinkGiven, pydantic.Field(max_length=_MAX_LINK_LENGTH)
    ] = pydantic.Field(alias="sourceLink")
    # The guide this is a new version of, whatever its source link says.
    guide_id: guidance_ids.DocumentId | None = pydantic.Field(
        default=None, alias="guideId"
    )
    sha256: Annotated[str, pydantic.AfterValidator(_validate_sha256)] | None = None
    schemes: _Schemes
    owner: _Owner
    goal: _Goal
    requirements: _Requirements
    systems: _Systems
    audience: _Audience

    @property
    def metadata(self) -> dict[str, Any]:
        """The details as the upload screens send them."""
        details = {
            "schemes": self.schemes,
            "owner": self.owner,
            "goal": self.goal,
            "requirements": self.requirements,
            "systems": self.systems,
            "audience": self.audience,
        }

        return guidance_models.details_as_now(details)


@dataclasses.dataclass(frozen=True)
class NamedDocument:
    """A document the manifest names, whether or not its guide's details are valid."""

    file: str
    sha256: str | None = None


def _message(error: pydantic_core.ErrorDetails) -> str:
    return error["msg"].removeprefix(_VALUE_ERROR)


def _field(error: pydantic_core.ErrorDetails) -> str | None:
    return shorten(str(error["loc"][0])) if error["loc"] else None


def _check_defaults(
    defaults: dict[str, Any],
) -> tuple[dict[str, Any], set[str], list[models.Problem]]:
    try:
        _DEFAULTS.validate_python(defaults)
    except pydantic.ValidationError as invalid:
        errors = invalid.errors()
    else:
        return defaults, set(), []

    refused = {str(error["loc"][0]) for error in errors}
    usable = {name: value for name, value in defaults.items() if name not in refused}
    problems = [
        _manifest_problem(f"defaults: {_message(error)}", _field(error))
        for error in errors
    ]
    return usable, refused, problems


def _problems_in_guide(
    number: int,
    given: dict[str, Any],
    invalid: pydantic.ValidationError,
    refused_defaults: set[str],
) -> list[models.Problem]:
    file = given.get("file")
    return [
        models.Problem(
            code=models.ProblemCode.INVALID_DETAILS,
            message=f"Guide {number}: {_message(error)}",
            file=shorten(file) if isinstance(file, str) else None,
            field=_field(error),
        )
        for error in invalid.errors()
        if not (error["type"] == "missing" and error["loc"][0] in refused_defaults)
    ]


def _check_guides(
    defaults: dict[str, Any], listed: list[Any]
) -> tuple[list[GuideDetails], list[models.Problem]]:
    guides: list[GuideDetails] = []
    usable, refused_defaults, problems = _check_defaults(defaults)

    for number, given in enumerate(listed, start=1):
        if len(problems) >= MAX_PROBLEMS:
            break

        if not isinstance(given, dict):
            problems.append(_manifest_problem(f"Guide {number} must be an object"))
            continue

        try:
            guides.append(GuideDetails.model_validate({**usable, **given}))
        except pydantic.ValidationError as invalid:
            problems += _problems_in_guide(number, given, invalid, refused_defaults)

    return guides, _limited(problems)


def _limited(problems: list[models.Problem]) -> list[models.Problem]:
    if len(problems) < MAX_PROBLEMS:
        return problems

    message = f"Only the first {MAX_PROBLEMS} problems with the manifest are given"
    return [*problems[:MAX_PROBLEMS], _manifest_problem(message)]


def _named_document(given: Any) -> NamedDocument | None:
    if not isinstance(given, dict):
        return None

    file = given.get("file")
    if not isinstance(file, str) or not file.strip():
        return None

    digest = given.get("sha256")
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest.strip()):
        return NamedDocument(file.strip())

    return NamedDocument(file.strip(), digest.strip())


def _named_documents(listed: list[Any]) -> list[NamedDocument]:
    documents = (_named_document(given) for given in listed)
    return [document for document in documents if document is not None]


def read(
    content: bytes,
) -> tuple[list[GuideDetails], list[NamedDocument], list[models.Problem]]:
    """The guides the manifest lists, every document it names, and what is wrong with
    it, up to `MAX_PROBLEMS`."""
    try:
        given = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError) as malformed:
        return [], [], [_manifest_problem(f"{NAME} is not valid JSON: {malformed}")]

    try:
        manifest = _Manifest.model_validate(given)
    except pydantic.ValidationError as invalid:
        problems = [
            _manifest_problem(_message(error), _field(error))
            for error in invalid.errors()
        ]
        return [], [], _limited(problems)

    guides, problems = _check_guides(manifest.defaults, manifest.guides)
    return guides, _named_documents(manifest.guides), problems
