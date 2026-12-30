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

        [guide], _, problems = manifest.read(content)

        assert problems == []
        assert guide.metadata == {
            **guide_bundles.DEFAULTS,
            "owner": "another@example.com",
            "schemeYear": 2026,
        }

    def test_can_have_the_version_number_the_guides_share(self):
        given = guide_bundles.guide()
        del given["versionNumber"]

        [guide], _, problems = manifest.read(
            guide_bundles.manifest(given, versionNumber="2.0")
        )

        assert problems == []
        assert guide.version_number == "2.0"

    def test_specific_to_no_scheme_are_kept_with_none(self):
        content = guide_bundles.manifest(
            guide_bundles.guide(schemes=["Not scheme-specific"])
        )

        [guide], _, _ = manifest.read(content)

        assert guide.metadata["schemes"] == []

    def test_can_name_the_guide_to_update(self):
        guide_id = uuid.uuid7()
        content = guide_bundles.manifest(guide_bundles.guide(guideId=str(guide_id)))

        [guide], _, _ = manifest.read(content)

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
            ("requirements", "x" * 1001),
            ("ownr", "a misspelt detail"),
            ("file", f"{'x' * 400}.docx"),
            ("versionNumber", f"1.{'0' * 20}"),
            ("sourceLink", f"{guide_bundles.SHAREPOINT}/{'x' * 4000}.docx"),
            ("sha256", "not a hash"),
            ("schemes", ["Countryside Stewardship"] * 2),
            ("systems", ["CRM"] * 101),
            ("owner", f"{'x' * 250}@example.com"),
        ],
    )
    def test_refused_are_a_problem_naming_the_guide_and_the_detail(self, field, value):
        content = guide_bundles.manifest(guide_bundles.guide(**{field: value}))

        guides, _, [problem] = manifest.read(content)

        assert guides == []
        assert problem.code is models.ProblemCode.INVALID_DETAILS
        assert problem.field == field
        assert problem.file == ("Claims.docx" if field != "file" else f"{'x' * 199}…")

    def test_every_problem_of_every_guide_is_found_at_once(self):
        first = guide_bundles.guide("First.docx", versionNumber="1", owner="")
        second = guide_bundles.guide("Second.docx")
        del second["sourceLink"]

        _, _, problems = manifest.read(guide_bundles.manifest(first, second))

        assert _fields(problems) == ["versionNumber", "owner", "sourceLink"]


class TestAManifest:
    def test_saved_with_a_byte_order_mark_is_read(self):
        content = b"\xef\xbb\xbf" + guide_bundles.manifest(guide_bundles.guide())

        guides, _, problems = manifest.read(content)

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
            json.dumps({"guides": [{}], "guide": []}).encode(),
        ],
    )
    def test_of_another_shape_is_a_problem(self, content):
        guides, _, [problem] = manifest.read(content)

        assert guides == []
        assert problem.code is models.ProblemCode.INVALID_MANIFEST

    def test_names_the_documents_of_refused_guides_too(self):
        content = guide_bundles.manifest(
            guide_bundles.guide("Kept.docx"),
            guide_bundles.guide(" Refused.docx ", owner=""),
        )

        guides, named, _ = manifest.read(content)

        assert [guide.file for guide in guides] == ["Kept.docx"]
        assert named == [
            manifest.NamedDocument("Kept.docx"),
            manifest.NamedDocument("Refused.docx"),
        ]

    @pytest.mark.parametrize(
        ("given", "kept"), [(f" {'aB' * 32} ", "aB" * 32), ("not a hash", None)]
    )
    def test_gives_a_refused_guides_hash_only_if_it_is_one(self, given, kept):
        content = guide_bundles.manifest(guide_bundles.guide(owner="", sha256=given))

        _, named, _ = manifest.read(content)

        assert named == [manifest.NamedDocument("Claims.docx", kept)]

    def test_names_no_document_where_a_guide_gives_none(self):
        content = guide_bundles.manifest({"file": 1}, {"file": " "}, {})

        _, named, _ = manifest.read(content)

        assert named == []

    def test_of_too_many_guides_is_one_problem(self):
        content = json.dumps({"guides": [{}] * (manifest.MAX_GUIDES + 1)}).encode()

        guides, _, [problem] = manifest.read(content)

        assert guides == []
        assert (problem.code, problem.field) == (
            models.ProblemCode.INVALID_MANIFEST,
            "guides",
        )


class TestTheDefaults:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("versionNumber", "1"),
            ("schemes", ["No such scheme"]),
            ("owner", None),
            ("requirements", ""),
            ("requirements", "x" * 1001),
            ("ownr", "a misspelt detail"),
            ("file", "Claims.docx"),
            ("sourceLink", f"{guide_bundles.SHAREPOINT}/Claims.docx"),
        ],
    )
    def test_refused_are_one_problem_however_many_guides_there_are(self, field, value):
        content = guide_bundles.manifest(
            guide_bundles.guide("One.docx"),
            guide_bundles.guide("Two.docx"),
            **{field: value},
        )

        _, _, [problem] = manifest.read(content)

        assert problem.code is models.ProblemCode.INVALID_MANIFEST
        assert (problem.file, problem.field) == ("manifest.json", field)

    def test_refused_do_not_hide_what_is_wrong_with_a_guide(self):
        content = guide_bundles.manifest(
            guide_bundles.guide(versionNumber="1"), owner=""
        )

        _, _, problems = manifest.read(content)

        assert _fields(problems) == ["owner", "versionNumber"]


class TestTheProblemsOfAManifest:
    @pytest.mark.parametrize(
        "details", [{"systems": ["x" * 100_000]}, {"x" * 100_000: "unknown"}]
    )
    def test_are_short_however_long_a_detail_is(self, details):
        content = guide_bundles.manifest(guide_bundles.guide(**details))

        _, _, [problem] = manifest.read(content)

        assert len(f"{problem.message}{problem.field}") < 1000

    def test_still_say_what_can_be_chosen_after_a_long_value(self):
        content = guide_bundles.manifest(guide_bundles.guide(systems=["x" * 100_000]))

        _, _, [problem] = manifest.read(content)

        assert "CRM" in problem.message

    def test_are_limited_in_number(self):
        unknown = {f"unknown{number}": "" for number in range(manifest.MAX_PROBLEMS)}
        content = guide_bundles.manifest(
            guide_bundles.guide("One.docx", **unknown),
            guide_bundles.guide("Two.docx", owner=""),
        )

        _, named, problems = manifest.read(content)

        assert len(problems) == manifest.MAX_PROBLEMS + 1
        assert problems[-1].code is models.ProblemCode.INVALID_MANIFEST
        assert [document.file for document in named] == ["One.docx", "Two.docx"]
