"""Finding a picture however Word drew it, so that none is dropped without a word."""

import io

import docx
import pytest
from docx.opc import constants, packuri
from docx.opc import part as opc_part
from docx.oxml import parser as oxml_parser

from app.guidance.parsing import errors, parser

_NAMESPACES = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)

_DRAWING = '<w:drawing><a:blip r:embed="{embed}"/></w:drawing>'
_VML = '<w:pict><v:shape><v:imagedata r:id="{embed}"/></v:shape></w:pict>'
_OBJECT = '<w:object><v:shape><v:imagedata r:id="{embed}"/></v:shape></w:object>'
_ALTERNATE = (
    "<mc:AlternateContent>"
    f'<mc:Choice Requires="wpg">{_DRAWING}</mc:Choice>'
    f"<mc:Fallback>{_VML}</mc:Fallback>"
    "</mc:AlternateContent>"
)
_TEXT_BOX = (
    "<w:drawing><w:txbxContent><w:p><w:r>"
    f"{_OBJECT}"
    "</w:r></w:p></w:txbxContent></w:drawing>"
)

_PLACEMENTS = pytest.mark.parametrize(
    "drawn",
    [_VML, _OBJECT, _ALTERNATE, _TEXT_BOX],
    ids=["vml", "embedded object", "alternate content", "in a text box"],
)


def _run(content: str) -> str:
    return f"<w:r>{content}</w:r>"


def _field(instruction: str, result: str) -> str:
    return (
        _run('<w:fldChar w:fldCharType="begin"/>')
        + _run(f"<w:instrText>{instruction}</w:instrText>")
        + _run('<w:fldChar w:fldCharType="separate"/>')
        + result
        + _run('<w:fldChar w:fldCharType="end"/>')
    )


def _guide(runs: str, picture_format: str = "png", *, linked: bool = False) -> bytes:
    """A guide with one section, holding one paragraph of `runs`. Each `{embed}` in them
    is the same picture's relationship id."""
    document = docx.Document()
    document.add_heading("Applying", level=1)

    if linked:
        embed = document.part.relate_to(
            "https://example.com/a.png",
            constants.RELATIONSHIP_TYPE.IMAGE,
            is_external=True,
        )
    else:
        picture = opc_part.Part(
            packuri.PackURI(f"/word/media/picture.{picture_format}"),
            f"image/{picture_format}",
            b"a picture",
            document.part.package,
        )
        embed = document.part.relate_to(picture, constants.RELATIONSHIP_TYPE.IMAGE)

    xml = f"<w:p {_NAMESPACES}>{runs.replace('{embed}', embed)}</w:p>"
    document.add_paragraph()._p.addnext(oxml_parser.parse_xml(xml))

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class TestAPictureThatCannotBeShown:
    @_PLACEMENTS
    def test_an_unsupported_picture_is_refused_and_counted_once(self, drawn):
        source = _guide(_run(drawn), "emf")

        with pytest.raises(errors.UnsupportedContentError) as refused:
            parser.parse_docx(source)

        [problem] = refused.value.problems
        assert problem.details == {"format": "emf", "count": 1}
        assert problem.locations[0].section_heading == "Applying"

    def test_a_vml_picture_kept_outside_the_file_says_nothing(self):
        runs = _run("<w:t>Send the form</w:t>") + _run(_VML)

        parsed = parser.parse_docx(_guide(runs, linked=True))

        assert parsed.images == []
        assert parsed.sections[0].content == "Send the form"


class TestAPictureThatIsShown:
    @_PLACEMENTS
    def test_a_supported_picture_is_shown_once(self, drawn):
        parsed = parser.parse_docx(_guide(_run(drawn)))

        [image] = parsed.images
        assert parsed.sections[0].content.count(f"![]({image.name})") == 1

    @pytest.mark.parametrize(
        "instruction",
        [
            'INCLUDEPICTURE "a.png"',
            "LINK Excel.Sheet.12",
            'HYPERLINK "https://a.example"',
        ],
    )
    def test_a_picture_a_field_renders_is_shown(self, instruction):
        parsed = parser.parse_docx(_guide(_field(instruction, _run(_OBJECT))))

        [image] = parsed.images
        assert parsed.sections[0].content == f"![]({image.name})"

    def test_text_in_the_same_run_as_a_picture_is_kept_in_order(self):
        runs = _run(f"<w:t>Before</w:t>{_OBJECT}<w:t>after</w:t>")

        parsed = parser.parse_docx(_guide(runs))

        [image] = parsed.images
        assert parsed.sections[0].content == f"Before![]({image.name})after"

    def test_every_picture_in_a_group_is_shown(self):
        parsed = parser.parse_docx(_guide(_run(_DRAWING + _DRAWING)))

        assert len(parsed.images) == 2
