"""The shapes the admin's search index routes take over HTTP. Pydantic, written into
the OpenAPI document, and spelt in camelCase on the wire.
"""

from __future__ import annotations

from typing import Literal

import pydantic


class RebuildRequest(pydantic.BaseModel):
    """Who asked for the rebuild: the hub user the UI vouches for. It is for the log
    only."""

    requested_by: str = pydantic.Field(
        alias="requestedBy", min_length=1, max_length=200
    )

    model_config = pydantic.ConfigDict(extra="forbid", populate_by_name=True)


class RebuildStarted(pydantic.BaseModel):
    """The rebuild has been started, not finished: how it went is in the log."""

    status: Literal["started"] = "started"
