"""The guides that maintainers chose for links, in a real MongoDB.

All fixture text is invented.
"""

from __future__ import annotations

import pytest

from app.guidance import ids, link_choices

FORM = "https://example.sharepoint.com/teams/team1234/claims/the%20claim%20form.docx"
FOLDER = "https://example.sharepoint.com/teams/team1234/claims/general"


@pytest.fixture
async def database(mongo_database):
    """With no choices, as one case's choices are another's."""
    await mongo_database[link_choices.LINK_CHOICES].delete_many({})
    await link_choices.ensure_indexes(mongo_database)
    return mongo_database


class TestAChoice:
    async def test_is_found_by_its_target(self, database):
        target = link_choices.Target(FORM, None)
        guide = ids.new_document_id()

        await link_choices.choose(database, target, guide)

        assert await link_choices.of(database, [target]) == {
            target: link_choices.Choice(target, guide)
        }

    async def test_made_again_replaces_the_guide_chosen(self, database):
        target = link_choices.Target(FORM, None)
        later = ids.new_document_id()
        await link_choices.choose(database, target, ids.new_document_id())

        await link_choices.choose(database, target, later)

        assert (await link_choices.of(database, [target]))[target].guide_id == later

    async def test_for_a_folder_is_its_words_own(self, database):
        """A folder holds many guides: each set of words names its own."""
        checks = link_choices.Target(FOLDER, "claim checks guide")
        reductions = link_choices.Target(FOLDER, "reductions guide")
        guide = ids.new_document_id()

        await link_choices.choose(database, checks, guide)

        assert list(await link_choices.of(database, [checks, reductions])) == [checks]

    async def test_removed_leaves_none(self, database):
        target = link_choices.Target(FORM, None)
        await link_choices.choose(database, target, ids.new_document_id())

        removed = await link_choices.remove(database, target)

        assert (removed, await link_choices.of(database, [target])) == (True, {})

    async def test_not_made_is_not_removed(self, database):
        removed = await link_choices.remove(database, link_choices.Target(FORM, None))

        assert removed is False
