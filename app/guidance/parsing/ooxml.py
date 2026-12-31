"""The bits of WordprocessingML that more than one part of the parser reads."""

from __future__ import annotations

from typing import Any

from docx.oxml.ns import qn

W_VAL = "w:val"

# A paragraph's own properties, read by every module that asks anything about the
# paragraph rather than about its runs: its borders, its numbering, its indent.
W_PPR = "w:pPr"

# What a text box holds. It is blocks of its own, read apart from the run that draws it.
TEXT_BOX = qn("w:txbxContent")

# Markup compatibility, spelled out because python-docx's namespace map has no "mc"
# prefix to resolve.
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_ALTERNATE_CONTENT = f"{_MC}AlternateContent"
_CHOICE = f"{_MC}Choice"
_FALLBACK = f"{_MC}Fallback"


def is_toggle_on(element: Any) -> bool:
    """Whether an OOXML boolean toggle is present and not explicitly disabled.

    Toggle properties are 'on' by their presence alone; they are turned off with
    w:val="false" or w:val="0".
    """
    if element is None:
        return False
    return element.get(qn(W_VAL)) not in ("false", "0")


def drawn_children(element: Any) -> list[Any]:
    """The children Word draws: one branch of an alternate, all of anything else.

    The first mc:Choice is what Word takes when it understands the markup that branch
    requires, which for a document it has just written it does; mc:Fallback is the
    answer only when there is no choice at all. Where an alternate offers several
    choices the first is still taken: picking properly would mean evaluating
    mc:Requires against a table of every namespace we can render, which is a great
    deal of machinery for a distinction Word itself rarely draws.
    """
    if element.tag != _ALTERNATE_CONTENT:
        return list(element)

    branch = element.find(_CHOICE)
    if branch is None:
        branch = element.find(_FALLBACK)
    return [] if branch is None else [branch]
