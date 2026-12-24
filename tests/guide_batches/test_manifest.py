"""Reading a batch's manifest. The reference data is `tests/conftest.py`'s."""

from __future__ import annotations

import json
import uuid

import pytest

from app.guide_batches import manifest, models
from tests.fixtures import guide_bundles


def _fields(problems: list[models.Problem]) -> list[str | None]:
    return [problem.field for problem in problems]


class TestAGuidesDetails:
    def test_are_the_manifests_defaults_under_its_own(self):
        content = guide_bundles.manifest(
            guide_bundles.guide(owner="another@example.com")
        )

        [guide], problems = manifest.read(content)

        assert problems == []
        assert guide.metadata == {
            **guide_bundles.DEFAULTS,
            "owner": "another@example.com",
            "schemeYear": 2026,
        }

    def test_specific_to_no_scheme_are_kept_with_none(self):
        content = guide_bundles.manifest(
            guide_bundles.guide(schemes=["Not scheme-specific"])
        )

        [guide], _ = manifest.read(content)

        assert guide.metadata["schemes"] == []

    def test_can_name_the_guide_to_update(self):
        guide_id = uuid.uuid7()
        content = guide_bundles.manifest(guide_bundles.guide(guideId=str(guide_id)))

        [guide], _ = manifest.read(content)

        assert guide.guide_id == guide_id

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("versionNumber", "1"),
            ("sourceLink", "https://example.com/Claims.docx"),
            ("guideTitle", "  "),
            ("guideTitle", "x" * 201),
            ("guideId", "not-an-id"),
            ("schemes", ["No such scheme"]),
            ("schemes", []),
            ("systems", ["No such system"]),
            ("audience", "Caseworker"),
            ("owner", "not an email address"),
            ("goal", "x" * 201),
            ("requirements", ""),
            ("ownr", "a misspelt detail"),
        ],
    )
    def test_refused_are_a_problem_naming_the_guide_and_the_detail(self, field, value):
        content = guide_bundles.manifest(guide_bundles.guide(**{field: value}))

        guides, [problem] = manifest.read(content)

        assert guides == []
        assert problem.code is models.ProblemCode.INVALID_DETAILS
        assert (problem.file, problem.field) == ("Claims.docx", field)

    def test_every_problem_of_every_guide_is_found_at_once(self):
        first = guide_bundles.guide("First.docx", versionNumber="1", owner="")
        second = guide_bundles.guide("Second.docx")
        del second["sourceLink"]

        _, problems = manifest.read(guide_bundles.manifest(first, second))

        assert _fields(problems) == ["versionNumber", "owner", "sourceLink"]


class TestAManifest:
    def test_saved_with_a_byte_order_mark_is_read(self):
        content = b"\xef\xbb\xbf" + guide_bundles.manifest(guide_bundles.guide())

        guides, problems = manifest.read(content)

        assert len(guides) == 1
        assert problems == []

    @pytest.mark.parametrize(
        "content",
        [
            b"{",
            b"\xff\xfe",
            b"[" * 100_000,
            b"[]",
            b"{}",
            json.dumps({"guides": []}).encode(),
            json.dumps({"guides": ["Claims.docx"]}).encode(),
            json.dumps({"defaults": [], "guides": [{}]}).encode(),
        ],
    )
    def test_of_another_shape_is_a_problem(self, content):
        guides, [problem] = manifest.read(content)

        assert guides == []
        assert problem.code is models.ProblemCode.INVALID_MANIFEST
