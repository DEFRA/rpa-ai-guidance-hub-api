"""Errors raised while reading a batch of guides."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.guide_batches import models


class RefusedBundleError(ValueError):
    """Raised for a zip file that is not a batch, with everything wrong with it."""

    def __init__(self, problems: Sequence[models.Problem]) -> None:
        super().__init__("; ".join(problem.message for problem in problems))
        self.problems = tuple(problems)
