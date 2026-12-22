import pytest

from app.guidance.parsing import errors, models, parser, problems
from tests.fixtures import word_documents


def _refused(source: bytes) -> errors.UnsupportedContentError:
    with pytest.raises(errors.UnsupportedContentError) as raised:
        parser.parse_docx(source)

    return raised.value


class TestUnsupportedPictures:
    @pytest.mark.parametrize("picture_format", ["emf", "wmf", "gif", "bmp", "tiff"])
    def test_a_guide_with_an_unsupported_picture_is_refused(self, picture_format):
        source = word_documents.with_pictures([("Applying", [picture_format])])

        refused = _refused(source)

        assert refused.problems == (
            problems.Problem(
                code=problems.ProblemCode.UNSUPPORTED_PICTURE,
                severity=problems.Severity.ERROR,
                locations=(
                    problems.Location(section_number="1", section_heading="Applying"),
                ),
                details={"format": picture_format, "count": 1},
            ),
        )

    def test_is_a_document_parse_error_so_retrying_is_not_tried(self):
        source = word_documents.with_pictures([("Applying", ["emf"])])

        assert isinstance(_refused(source), errors.DocumentParseError)

    def test_every_format_and_every_section_is_reported_at_once(self):
        source = word_documents.with_pictures(
            [
                ("Applying", ["png", "emf"]),
                ("Checking", ["wmf"]),
                ("Paying", ["emf", "emf"]),
            ]
        )

        refused = _refused(source)

        by_format = {problem.details["format"]: problem for problem in refused.problems}

        assert by_format.keys() == {"emf", "wmf"}

        assert by_format["emf"].details["count"] == 3
        assert [
            (location.section_number, location.section_heading)
            for location in by_format["emf"].locations
        ] == [("1", "Applying"), ("3", "Paying")]

        assert [location.section_number for location in by_format["wmf"].locations] == [
            "2"
        ]

    def test_each_format_is_counted_in_each_section(self):
        source = word_documents.with_pictures(
            [("Applying", ["emf", "gif", "emf"]), ("Checking", ["gif", "png"])]
        )

        refused = _refused(source)

        counts = {
            (problem.details["format"], location.section_number): location.count
            for problem in refused.problems
            for location in problem.locations
        }
        assert counts == {("emf", "1"): 2, ("gif", "1"): 1, ("gif", "2"): 1}

    def test_a_section_with_many_is_listed_once(self):
        source = word_documents.with_pictures([("Applying", ["emf"] * 5)])

        [problem] = _refused(source).problems

        assert problem.details["count"] == 5
        assert [location.count for location in problem.locations] == [5]

    def test_says_what_is_wrong_where_and_how_to_fix_it(self):
        source = word_documents.with_pictures(
            [("Applying", ["emf", "emf"]), ("Checking", ["wmf"])]
        )

        assert str(_refused(source)) == (
            "The guide has pictures in a format the hub cannot show. "
            "2 EMF pictures, in 1 Applying. "
            "1 WMF picture, in 2 Checking. "
            "Save each picture as a PNG or JPEG and insert it again."
        )

    def test_a_guide_with_only_supported_pictures_is_read(self):
        source = word_documents.with_pictures([("Applying", ["png", "jpeg", "webp"])])

        assert len(parser.parse_docx(source).images) == 3

    def test_a_metafile_ahead_of_the_first_heading_is_dropped_not_refused(self):
        """A cover logo is never shown, so it does not stop the guide uploading."""
        source = word_documents.with_pictures([("Applying", ["png"])], cover=["emf"])

        assert len(parser.parse_docx(source).images) == 1


class TestUnsupportedFormat:
    @pytest.mark.parametrize(
        ("name", "content_type", "found"),
        [
            ("a.emf", "image/x-emf", "emf"),
            ("a.wmf", "image/x-wmf", "wmf"),
            ("a.bin", "image/emf", "emf"),
            ("a.EMF", "application/octet-stream", "emf"),
            ("a.png", "image/png", None),
            ("a.jpeg", "image/jpeg", None),
            ("a.jpg", "image/jpg", None),
            ("a.PNG", "IMAGE/PNG", None),
            ("a.webp", "image/webp", None),
            ("a.gif", "image/gif", "gif"),
            ("a.svg", "image/svg+xml", "svg"),
            ("a.new", "image/x-new", "new"),
            ("a.png", "image/x-emf", "emf"),
            ("a.emf", "image/png", "emf"),
            ("a.bin", "image/png", "bin"),
            ("a.png", "application/octet-stream", "unknown"),
            ("a.", "application/octet-stream", "unknown"),
        ],
    )
    def test_is_any_not_supported_by_both_name_and_content_type(
        self, name, content_type, found
    ):
        section = models.MarkdownSection(heading="Applying")
        section.images.append(models.Image(name=name, content_type=content_type))

        found_problems = problems.unsupported_pictures([section])

        assert [problem.details["format"] for problem in found_problems] == (
            [found] if found else []
        )

    def test_an_appendix_is_located_by_its_letter(self):
        appendix = models.MarkdownSection(heading="Annex forms", appendix=True)
        appendix.images.append(models.Image(name="a.emf", content_type="image/x-emf"))

        [problem] = problems.unsupported_pictures([appendix])

        assert problem.locations == (
            problems.Location(section_number="A", section_heading="Annex forms"),
        )
