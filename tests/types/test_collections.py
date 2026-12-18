#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
from parameterized import parameterized

from synapse.types.collections import FiniteCofiniteSet

from tests.unittest import TestCase


class FiniteCofiniteSetTestCase(TestCase):
    """
    Tests for `FiniteCofiniteSet`.
    """

    @parameterized.expand(
        [
            ("empty finite", FiniteCofiniteSet.of(set()), False),
            ("non-empty finite", FiniteCofiniteSet.of({1}), True),
            ("everything", FiniteCofiniteSet.all_except(set()), True),
            ("cofinite", FiniteCofiniteSet.all_except({1, 2}), True),
        ]
    )
    def test_bool(self, name: str, s: FiniteCofiniteSet[int], expected: bool) -> None:
        self.assertEqual(bool(s), expected, repr(s))

    @parameterized.expand(
        [
            ("empty finite", FiniteCofiniteSet.of(set()), 1, False),
            ("finite, present", FiniteCofiniteSet.of({1, 2}), 1, True),
            ("finite, absent", FiniteCofiniteSet.of({1, 2}), 3, False),
            ("everything", FiniteCofiniteSet.all_except(set()), 1, True),
            ("cofinite, excluded", FiniteCofiniteSet.all_except({1, 2}), 1, False),
            ("cofinite, not excluded", FiniteCofiniteSet.all_except({1, 2}), 3, True),
        ]
    )
    def test_contains(
        self, name: str, s: FiniteCofiniteSet[int], needle: int, expected: bool
    ) -> None:
        self.assertEqual(needle in s, expected, f"{needle} ∈ {s!r}")

    @parameterized.expand(
        [
            (
                "empty finite",
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "everything",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.of(set()),
            ),
            (
                "finite",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({1, 2}),
            ),
            (
                "cofinite",
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.of({1, 2}),
            ),
        ]
    )
    def test_invert(
        self,
        name: str,
        s: FiniteCofiniteSet[int],
        expected: FiniteCofiniteSet[int],
    ) -> None:
        self.assertEqual(~s, expected, f"~{s!r}")

    @parameterized.expand(
        [
            (
                "empty ∩ empty",
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.of(set()),
            ),
            (
                "everything ∩ everything",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "everything ∩ empty",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.of(set()),
            ),
            (
                "everything ∩ finite",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.of({1, 2}),
            ),
            (
                "everything ∩ cofinite",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.all_except({1, 2}),
            ),
            (
                "finite ∩ finite, overlapping",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.of({2, 3}),
                FiniteCofiniteSet.of({2}),
            ),
            (
                "finite ∩ finite, disjoint",
                FiniteCofiniteSet.of({1}),
                FiniteCofiniteSet.of({2}),
                FiniteCofiniteSet.of(set()),
            ),
            (
                "cofinite ∩ cofinite",
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.all_except({2, 3}),
                FiniteCofiniteSet.all_except({1, 2, 3}),
            ),
            (
                "finite ∩ cofinite, overlapping",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({2, 3}),
                FiniteCofiniteSet.of({1}),
            ),
            (
                "finite ∩ cofinite, all excluded",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.of(set()),
            ),
            (
                "finite ∩ cofinite, disjoint",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({3}),
                FiniteCofiniteSet.of({1, 2}),
            ),
        ]
    )
    def test_and(
        self,
        name: str,
        a: FiniteCofiniteSet[int],
        b: FiniteCofiniteSet[int],
        expected: FiniteCofiniteSet[int],
    ) -> None:
        """
        Tests `FiniteCofiniteSet.__and__`, in both directions
        (as it should be commutative).
        """
        self.assertEqual(a & b, expected, f"{a!r} ∩ {b!r}")
        self.assertEqual(b & a, expected, f"{b!r} ∩ {a!r}")

    @parameterized.expand(
        [
            (
                "empty ∪ empty",
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.of(set()),
            ),
            (
                "everything ∪ everything",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "everything ∪ empty",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "everything ∪ finite",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "everything ∪ cofinite",
                FiniteCofiniteSet.all_except(set()),
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "empty ∪ finite",
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.of({1, 2}),
            ),
            (
                "empty ∪ cofinite",
                FiniteCofiniteSet.of(set()),
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.all_except({1, 2}),
            ),
            (
                "finite ∪ finite",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.of({2, 3}),
                FiniteCofiniteSet.of({1, 2, 3}),
            ),
            (
                "cofinite ∪ cofinite, overlapping",
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.all_except({2, 3}),
                FiniteCofiniteSet.all_except({2}),
            ),
            (
                "cofinite ∪ cofinite, disjoint",
                FiniteCofiniteSet.all_except({1}),
                FiniteCofiniteSet.all_except({2}),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "finite ∪ cofinite, overlapping",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({2, 3}),
                FiniteCofiniteSet.all_except({3}),
            ),
            (
                "finite ∪ cofinite, covers excluded",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({1, 2}),
                FiniteCofiniteSet.all_except(set()),
            ),
            (
                "finite ∪ cofinite, disjoint",
                FiniteCofiniteSet.of({1, 2}),
                FiniteCofiniteSet.all_except({3}),
                FiniteCofiniteSet.all_except({3}),
            ),
        ]
    )
    def test_or(
        self,
        name: str,
        a: FiniteCofiniteSet[int],
        b: FiniteCofiniteSet[int],
        expected: FiniteCofiniteSet[int],
    ) -> None:
        """
        Tests `FiniteCofiniteSet.__or__`, in both directions
        (as it should be commutative).
        """
        self.assertEqual(a | b, expected, f"{a!r} ∪ {b!r}")
        self.assertEqual(b | a, expected, f"{b!r} ∪ {a!r}")
