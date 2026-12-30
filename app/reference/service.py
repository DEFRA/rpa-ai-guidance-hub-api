from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from app import config

type ReferenceType = Literal["schemes", "systems", "audience", "guidanceType"]


def options(reference_type: ReferenceType) -> list[dict[str, str]]:
    reference = config.get_config()

    match reference_type:
        case "schemes":
            return reference.reference_schemes
        case "systems":
            return reference.reference_systems
        case "audience":
            return reference.reference_audiences
        case "guidanceType":
            return reference.reference_guidance_types


def labels(reference_type: ReferenceType) -> list[str]:
    return [option["label"] for option in options(reference_type)]


def unknown_values(reference_type: ReferenceType, values: Iterable[str]) -> list[str]:
    allowed = set(labels(reference_type))
    return [value for value in values if value not in allowed]
