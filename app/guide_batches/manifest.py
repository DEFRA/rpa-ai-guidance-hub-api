"""The `manifest.json` of a batch: each guide's document, and the details the upload
screens would ask for.

    {"defaults": {"owner": "..."}, "guides": [{"file": "Claims.docx", ...}]}

`defaults` gives the details that guides share, and each guide can override them. The
details are checked here as the UI checks them on its screens, as the API keeps a guide's
metadata uninterpreted.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

import pydantic

from app import config
from app.guidance import ids as guidance_ids
from app.guidance import models as guidance_models
from app.guidance import schemas as guidance_schemas
from app.guide_batches import models

_MAX_TITLE_LENGTH = 200
_MAX_GOAL_LENGTH = 200
_EMAIL = re.compile(r"[^@\s]+@[^@\s.]+(\.[^@\s.]+)+")
_VALUE_ERROR = "Value error, "

_Text = Annotated[str, pydantic.Field(min_length=1)]
_Chosen = Annotated[list[str], pydantic.Field(min_length=1)]

NAME = "manifest.json"


def _validate_email(owner: str) -> str:
    if not _EMAIL.fullmatch(owner):
        message = "must be an email address"
        raise ValueError(message)

    return owner


def _validate_against_reference_data(
    name: Literal["reference_schemes", "reference_systems", "reference_audiences"],
    *others: str,
) -> pydantic.AfterValidator:
    """Refuse a value that the reference data does not have."""

    def check(chosen: list[str]) -> list[str]:
        options = getattr(config.get_config(), name)
        allowed = [*(option["label"] for option in options), *others]
        unknown = [value for value in chosen if value not in allowed]

        if unknown:
            message = f"{', '.join(unknown)} is not one of: {', '.join(allowed)}"
            raise ValueError(message)

        return chosen

    return pydantic.AfterValidator(check)


def _problems_in_guide(
    number: int, file: object, refused: pydantic.ValidationError
) -> list[models.Problem]:
    return [
        models.Problem(
            code=models.ProblemCode.INVALID_DETAILS,
            message=f"Guide {number}: {error['msg'].removeprefix(_VALUE_ERROR)}",
            file=file if isinstance(file, str) else None,
            field=str(error["loc"][0]),
        )
        for error in refused.errors()
    ]


def _manifest_problem(message: str, field: str | None = None) -> models.Problem:
    return models.Problem(
        models.ProblemCode.INVALID_MANIFEST, message, file=NAME, field=field
    )


class GuideDetails(pydantic.BaseModel):
    """What the manifest says of one guide, over its defaults."""

    model_config = pydantic.ConfigDict(extra="forbid", str_strip_whitespace=True)

    file: _Text
    title: Annotated[
        guidance_schemas.Title | None,
        pydantic.Field(alias="guideTitle", max_length=_MAX_TITLE_LENGTH),
    ] = None
    version_number: guidance_schemas.VersionNumber = pydantic.Field(
        alias="versionNumber"
    )
    source_link: guidance_schemas.SourceLinkGiven = pydantic.Field(alias="sourceLink")
    # The guide this is a new version of, whatever its source link says.
    guide_id: guidance_ids.DocumentId | None = pydantic.Field(
        default=None, alias="guideId"
    )
    sha256: str | None = None
    schemes: Annotated[
        _Chosen,
        _validate_against_reference_data(
            "reference_schemes", guidance_models.NOT_SCHEME_SPECIFIC
        ),
    ]
    owner: Annotated[str, pydantic.AfterValidator(_validate_email)]
    goal: Annotated[_Text, pydantic.Field(max_length=_MAX_GOAL_LENGTH)]
    requirements: _Text
    systems: Annotated[_Chosen, _validate_against_reference_data("reference_systems")]
    audience: Annotated[
        _Chosen, _validate_against_reference_data("reference_audiences")
    ]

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


def read(content: bytes) -> tuple[list[GuideDetails], list[models.Problem]]:
    """The guides the manifest lists, and everything wrong with it."""
    try:
        manifest = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError) as malformed:
        return [], [_manifest_problem(f"{NAME} is not valid JSON: {malformed}")]

    if not isinstance(manifest, dict):
        return [], [
            _manifest_problem(f"{NAME} must be an object with a list of guides")
        ]

    defaults = manifest.get("defaults", {})
    listed = manifest.get("guides")

    if not isinstance(defaults, dict):
        return [], [_manifest_problem("defaults must be an object", field="defaults")]

    if not isinstance(listed, list) or not listed:
        return [], [
            _manifest_problem("guides must list at least one guide", field="guides")
        ]

    guides: list[GuideDetails] = []
    problems: list[models.Problem] = []

    for number, given in enumerate(listed, start=1):
        if not isinstance(given, dict):
            problems.append(_manifest_problem(f"Guide {number} must be an object"))
            continue

        try:
            guides.append(GuideDetails.model_validate({**defaults, **given}))
        except pydantic.ValidationError as refused:
            file = given.get("file")
            problems += _problems_in_guide(number, file, refused)

    return guides, problems
