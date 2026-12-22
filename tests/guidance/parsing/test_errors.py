"""Every way a file can fail to parse says why with a code, not only a message."""

from collections.abc import Callable

import pytest

from app.guidance.documents.staging import models as staging_models
from app.guidance.parsing import errors, parser
from tests.fixtures import word_documents


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (lambda: b"not a docx file", errors.ParseErrorCode.NOT_A_ZIP),
        (
            word_documents.not_an_office_package,
            errors.ParseErrorCode.NOT_AN_OFFICE_PACKAGE,
        ),
        (word_documents.not_a_word_document, errors.ParseErrorCode.NOT_A_WORD_DOCUMENT),
        (word_documents.with_malformed_xml, errors.ParseErrorCode.MALFORMED_XML),
        (
            lambda: word_documents.with_pictures([("Applying", ["emf"])]),
            errors.ParseErrorCode.UNSUPPORTED_CONTENT,
        ),
    ],
    ids=["not a zip", "not an office package", "not word", "malformed xml", "emf"],
)
def test_each_failure_carries_its_code(
    source: Callable[[], bytes], code: errors.ParseErrorCode
):
    unreadable = source()

    with pytest.raises(errors.DocumentParseError) as raised:
        parser.parse_docx(unreadable)

    assert raised.value.code is code


def test_a_save_can_be_recorded_with_every_parse_code():
    """Conversion records a parse failure's code as a save code of the same value."""
    parse_codes = {code.value for code in errors.ParseErrorCode}
    save_codes = {code.value for code in staging_models.SaveErrorCode}

    assert parse_codes <= save_codes
