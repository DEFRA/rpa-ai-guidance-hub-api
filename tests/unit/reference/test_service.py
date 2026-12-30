"""The reference data is `tests/conftest.py`'s."""

from __future__ import annotations

import pytest

from app.reference import service


class TestReferenceData:
    @pytest.mark.parametrize(
        ("detail", "label"),
        [
            ("schemes", "Countryside Stewardship"),
            ("systems", "CRM"),
            ("audience", "Caseworker"),
            ("guidanceType", "Process guide"),
        ],
    )
    def test_has_the_labels_of_each_detail(self, detail, label):
        assert label in service.labels(detail)

    def test_gives_unknown_values_in_their_order(self):
        values = ["Second unknown", "CRM", "First unknown"]

        assert service.unknown_values("systems", values) == [
            "Second unknown",
            "First unknown",
        ]

    def test_matches_a_label_exactly(self):
        assert service.unknown_values("systems", ["crm"]) == ["crm"]
