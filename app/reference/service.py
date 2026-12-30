from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from app import config

type Detail = Literal["schemes", "systems", "audience", "guidanceType"]


def options(detail: Detail) -> list[dict[str, str]]:
    reference = config.get_config()

    match detail:
        case "schemes":
            return reference.reference_schemes
        case "systems":
            return reference.reference_systems
        case "audience":
            return reference.reference_audiences
        case "guidanceType":
            return reference.reference_guidance_types


def labels(detail: Detail) -> list[str]:
    return [option["label"] for option in options(detail)]


def unknown_values(detail: Detail, values: Iterable[str]) -> list[str]:
    allowed = set(labels(detail))
    return [value for value in values if value not in allowed]
