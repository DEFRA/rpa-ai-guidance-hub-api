"""The id of a batch of guides: a uuid, version 7, stored in Mongo as a native UUID."""

from __future__ import annotations

import uuid
from typing import NewType

BatchId = NewType("BatchId", uuid.UUID)


def new_batch_id() -> BatchId:
    return BatchId(uuid.uuid7())
