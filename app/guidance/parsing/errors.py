"""Errors raised while reading guidance documents."""

from __future__ import annotations

import enum

from app.guidance.parsing import problems as parse_problems


class ParseErrorCode(enum.StrEnum):
    NOT_A_ZIP = "not_a_zip"
    NOT_AN_OFFICE_PACKAGE = "not_an_office_package"
    NOT_A_WORD_DOCUMENT = "not_a_word_document"
    MALFORMED_XML = "malformed_xml"
    UNSUPPORTED_CONTENT = "unsupported_content"


class DocumentParseError(Exception):
    """Raised when a source file cannot be read as a Word (.docx) package."""

    def __init__(self, message: str, *, code: ParseErrorCode) -> None:
        super().__init__(message)
        self.code = code


class UnsupportedContentError(DocumentParseError):
    """Raised when a Word document reads, but holds content the hub cannot show."""

    def __init__(self, problems: list[parse_problems.Problem]) -> None:
        super().__init__(
            parse_problems.summary(problems),
            code=ParseErrorCode.UNSUPPORTED_CONTENT,
        )

        self.problems = tuple(problems)
