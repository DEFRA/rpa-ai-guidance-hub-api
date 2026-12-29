"""A batch of guides, to and from its Mongo record."""

from __future__ import annotations

import datetime as dt

from app.guidance import ids as guidance_ids
from app.guide_batches import models


class TestABatchAsStored:
    def test_its_guides_and_problems_are_read_back_as_they_were(self):
        now = dt.datetime.now(tz=dt.UTC)
        batch = models.GuideBatch(
            file_id="zip-1",
            status=models.BatchStatus.FAILED,
            created_at=now,
            updated_at=now,
            expires_at=now,
            guides=(
                models.BatchGuide(
                    file="Claims.docx",
                    upload_id="upload-1",
                    file_id="file-1",
                    version_number="1.0",
                    source_link="https://example.sharepoint.com/Claims.docx",
                    metadata={"schemes": []},
                    replaces=models.ReplacedVersion(
                        guidance_ids.new_document_id(),
                        guidance_ids.new_version_id(),
                        "Claims",
                        "0.9",
                    ),
                ),
            ),
            problems=(
                models.Problem(
                    models.ProblemCode.FILE_MISSING, "Not in the zip", "Claims.docx"
                ),
            ),
        )

        assert models.GuideBatch.from_document(batch.to_document()) == batch
