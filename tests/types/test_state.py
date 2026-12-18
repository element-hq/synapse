from typing import Mapping

from immutabledict import immutabledict
from parameterized import parameterized

from synapse.api.constants import EventTypes
from synapse.types.collections import FiniteCofiniteSet
from synapse.types.state import _ALL_NON_MEMBER_STATE_FILTER, StateFilter, StateSet

from tests.unittest import TestCase


class StateFilterDifferenceTestCase(TestCase):
    def assert_difference(
        self, minuend: StateFilter, subtrahend: StateFilter, expected: StateFilter
    ) -> None:
        self.assertEqual(
            minuend.approx_difference(subtrahend),
            expected,
            f"StateFilter difference not correct:\n\n\t{minuend!r}\nminus\n\t{subtrahend!r}\nwas\n\t{minuend.approx_difference(subtrahend)}\nexpected\n\t{expected}",
        )

    def test_state_filter_difference_no_include_other_minus_no_include_other(
        self,
    ) -> None:
        """
        Tests the StateFilter.approx_difference method
        where, in a.approx_difference(b), both a and b do not have the
        include_others flag set.
        """
        # (wildcard on state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.Create: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.CanonicalAlias: None},
                include_others=False,
            ),
            StateFilter.freeze({EventTypes.Create: None}, include_others=False),
        )

        # (wildcard on state keys) - (specific state keys)
        # This one is an over-approximation because we can't represent
        # 'all state keys except a few named examples'
        self.assert_difference(
            StateFilter.freeze({EventTypes.Member: None}, include_others=False),
            StateFilter.freeze(
                {EventTypes.Member: {"@wombat:spqr"}},
                include_others=False,
            ),
            StateFilter.freeze({EventTypes.Member: None}, include_others=False),
        )

        # (wildcard on state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
        )

        # (specific state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {EventTypes.CanonicalAlias: {""}},
                include_others=False,
            ),
        )

        # (specific state keys) - (specific state keys)
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr"},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
        )

        # (specific state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
        )

    def test_state_filter_difference_include_other_minus_no_include_other(self) -> None:
        """
        Tests the StateFilter.approx_difference method
        where, in a.approx_difference(b), only a has the include_others flag set.
        """
        # (wildcard on state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.Create: None},
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.CanonicalAlias: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Create: None,
                    EventTypes.Member: set(),
                    EventTypes.CanonicalAlias: set(),
                },
                include_others=True,
            ),
        )

        # (wildcard on state keys) - (specific state keys)
        # This one is an over-approximation because we can't represent
        # 'all state keys except a few named examples'
        # This also shows that the resultant state filter is normalised.
        self.assert_difference(
            StateFilter.freeze({EventTypes.Member: None}, include_others=True),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr"},
                    EventTypes.Create: {""},
                },
                include_others=False,
            ),
            StateFilter(types=immutabledict(), include_others=True),
        )

        # (wildcard on state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=False,
            ),
            StateFilter(
                types=immutabledict(),
                include_others=True,
            ),
        )

        # (specific state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.CanonicalAlias: {""},
                    EventTypes.Member: set(),
                },
                include_others=True,
            ),
        )

        # (specific state keys) - (specific state keys)
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr"},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
        )

        # (specific state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
        )

    def test_state_filter_difference_include_other_minus_include_other(self) -> None:
        """
        Tests the StateFilter.approx_difference method
        where, in a.approx_difference(b), both a and b have the include_others
        flag set.
        """
        # (wildcard on state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.Create: None},
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.CanonicalAlias: None},
                include_others=True,
            ),
            StateFilter(types=immutabledict(), include_others=False),
        )

        # (wildcard on state keys) - (specific state keys)
        # This one is an over-approximation because we can't represent
        # 'all state keys except a few named examples'
        self.assert_difference(
            StateFilter.freeze({EventTypes.Member: None}, include_others=True),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.CanonicalAlias: None},
                include_others=False,
            ),
        )

        # (wildcard on state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
        )

        # (specific state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=True,
            ),
            StateFilter(
                types=immutabledict(),
                include_others=False,
            ),
        )

        # (specific state keys) - (specific state keys)
        # This one is an over-approximation because we can't represent
        # 'all state keys except a few named examples'
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                    EventTypes.Create: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr"},
                    EventTypes.Create: set(),
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@spqr:spqr"},
                    EventTypes.Create: {""},
                },
                include_others=False,
            ),
        )

        # (specific state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                },
                include_others=False,
            ),
        )

    def test_state_filter_difference_no_include_other_minus_include_other(self) -> None:
        """
        Tests the StateFilter.approx_difference method
        where, in a.approx_difference(b), only b has the include_others flag set.
        """
        # (wildcard on state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.Create: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None, EventTypes.CanonicalAlias: None},
                include_others=True,
            ),
            StateFilter(types=immutabledict(), include_others=False),
        )

        # (wildcard on state keys) - (specific state keys)
        # This one is an over-approximation because we can't represent
        # 'all state keys except a few named examples'
        self.assert_difference(
            StateFilter.freeze({EventTypes.Member: None}, include_others=False),
            StateFilter.freeze(
                {EventTypes.Member: {"@wombat:spqr"}},
                include_others=True,
            ),
            StateFilter.freeze({EventTypes.Member: None}, include_others=False),
        )

        # (wildcard on state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
        )

        # (specific state keys) - (wildcard on state keys):
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=True,
            ),
            StateFilter(
                types=immutabledict(),
                include_others=False,
            ),
        )

        # (specific state keys) - (specific state keys)
        # This one is an over-approximation because we can't represent
        # 'all state keys except a few named examples'
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr"},
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@spqr:spqr"},
                },
                include_others=False,
            ),
        )

        # (specific state keys) - (no state keys)
        self.assert_difference(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                    EventTypes.CanonicalAlias: {""},
                },
                include_others=False,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: set(),
                },
                include_others=True,
            ),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:spqr", "@spqr:spqr"},
                },
                include_others=False,
            ),
        )

    def test_state_filter_difference_simple_cases(self) -> None:
        """
        Tests some very simple cases of the StateFilter approx_difference,
        that are not explicitly tested by the more in-depth tests.
        """

        self.assert_difference(StateFilter.all(), StateFilter.all(), StateFilter.none())

        self.assert_difference(
            StateFilter.all(),
            StateFilter.none(),
            StateFilter.all(),
        )


class StateFilterTestCase(TestCase):
    def test_return_expanded(self) -> None:
        """
        Tests the behaviour of the return_expanded() function that expands
        StateFilters to include more state types (for the sake of cache hit rate).
        """

        self.assertEqual(StateFilter.all().return_expanded(), StateFilter.all())

        self.assertEqual(StateFilter.none().return_expanded(), StateFilter.none())

        # Concrete-only state filters stay the same
        # (Case: mixed filter)
        self.assertEqual(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:test", "@alicia:test"},
                    "some.other.state.type": {""},
                },
                include_others=False,
            ).return_expanded(),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:test", "@alicia:test"},
                    "some.other.state.type": {""},
                },
                include_others=False,
            ),
        )

        # Concrete-only state filters stay the same
        # (Case: non-member-only filter)
        self.assertEqual(
            StateFilter.freeze(
                {"some.other.state.type": {""}}, include_others=False
            ).return_expanded(),
            StateFilter.freeze({"some.other.state.type": {""}}, include_others=False),
        )

        # Concrete-only state filters stay the same
        # (Case: member-only filter)
        self.assertEqual(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:test", "@alicia:test"},
                },
                include_others=False,
            ).return_expanded(),
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:test", "@alicia:test"},
                },
                include_others=False,
            ),
        )

        # Wildcard member-only state filters stay the same
        self.assertEqual(
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ).return_expanded(),
            StateFilter.freeze(
                {EventTypes.Member: None},
                include_others=False,
            ),
        )

        # If there is a wildcard in the non-member portion of the filter,
        # it's expanded to include ALL non-member events.
        # (Case: mixed filter)
        self.assertEqual(
            StateFilter.freeze(
                {
                    EventTypes.Member: {"@wombat:test", "@alicia:test"},
                    "some.other.state.type": None,
                },
                include_others=False,
            ).return_expanded(),
            StateFilter.freeze(
                {EventTypes.Member: {"@wombat:test", "@alicia:test"}},
                include_others=True,
            ),
        )

        # If there is a wildcard in the non-member portion of the filter,
        # it's expanded to include ALL non-member events.
        # (Case: non-member-only filter)
        self.assertEqual(
            StateFilter.freeze(
                {
                    "some.other.state.type": None,
                },
                include_others=False,
            ).return_expanded(),
            StateFilter.freeze({EventTypes.Member: set()}, include_others=True),
        )
        self.assertEqual(
            StateFilter.freeze(
                {
                    "some.other.state.type": None,
                    "yet.another.state.type": {"wombat"},
                },
                include_others=False,
            ).return_expanded(),
            StateFilter.freeze({EventTypes.Member: set()}, include_others=True),
        )


def _state_set(
    by_type: Mapping[str, FiniteCofiniteSet[str]],
    others: FiniteCofiniteSet[str],
) -> StateSet:
    return StateSet(
        state_keys_by_type=immutabledict(by_type),
        state_keys_for_other_types=others,
    )


_NOTHING = _state_set({}, FiniteCofiniteSet.of(set()))
_EVERYTHING = _state_set({}, FiniteCofiniteSet.all_except(set()))


class StateSetTestCase(TestCase):
    """
    Tests for `StateSet`.
    """

    @parameterized.expand(
        [
            (
                "type entry equal to default (empty) is dropped",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of(set())},
                    FiniteCofiniteSet.of(set()),
                ),
                _NOTHING,
            ),
            (
                "type entry equal to default (everything) is dropped",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.all_except(set()),
                ),
                _EVERYTHING,
            ),
            (
                "only type entries equal to default are dropped",
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"}),
                        EventTypes.Create: FiniteCofiniteSet.of({""}),
                    },
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
        ]
    )
    def test_canonicalisation(self, name: str, s: StateSet, expected: StateSet) -> None:
        self.assertEqual(s, expected)
        self.assertEqual(s.state_keys_by_type, expected.state_keys_by_type)

    @parameterized.expand(
        [
            ("no pairs", [], _NOTHING),
            (
                "concrete pair",
                [(EventTypes.Create, "")],
                _state_set(
                    {EventTypes.Create: FiniteCofiniteSet.of({""})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "concrete pairs of same type are merged",
                [
                    (EventTypes.Member, "@alicia:test"),
                    (EventTypes.Member, "@bertrand:test"),
                    (EventTypes.Member, "@alicia:test"),
                ],
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@alicia:test", "@bertrand:test"}
                        )
                    },
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "wildcard state key",
                [(EventTypes.Member, None)],
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "wildcard state key subsumes concrete pair (concrete first)",
                [(EventTypes.Member, "@alicia:test"), (EventTypes.Member, None)],
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "wildcard state key subsumes concrete pair (wildcard first)",
                [(EventTypes.Member, None), (EventTypes.Member, "@alicia:test")],
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "wildcard event type",
                [(None, "")],
                _state_set({}, FiniteCofiniteSet.of({""})),
            ),
            (
                "wildcard event type merges into concrete types",
                [(EventTypes.Member, "@alicia:test"), (None, "")],
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test", ""})},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
            (
                "wildcard event type does not affect wildcard state keys",
                [(EventTypes.Member, None), (None, "")],
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
            (
                "mixture",
                [
                    (EventTypes.Member, "@alicia:test"),
                    (EventTypes.Create, None),
                    (None, ""),
                    (None, "@bertrand:test"),
                ],
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@alicia:test", "@bertrand:test", ""}
                        ),
                        EventTypes.Create: FiniteCofiniteSet.all_except(set()),
                    },
                    FiniteCofiniteSet.of({"", "@bertrand:test"}),
                ),
            ),
            ("wildcard everything", [(None, None)], _EVERYTHING),
            (
                "wildcard everything subsumes other pairs",
                [
                    (EventTypes.Member, "@alicia:test"),
                    (EventTypes.Create, None),
                    (None, ""),
                    (None, None),
                    (EventTypes.Name, ""),
                ],
                _EVERYTHING,
            ),
        ]
    )
    def test_from_pairs(
        self,
        name: str,
        pairs: list[tuple[str | None, str | None]],
        expected: StateSet,
    ) -> None:
        self.assertEqual(StateSet.from_pairs(pairs), expected)
        # Also check that a one-shot iterator is accepted
        self.assertEqual(StateSet.from_pairs(iter(pairs)), expected)

    @parameterized.expand(
        [
            ("nothing", _NOTHING, False),
            ("everything", _EVERYTHING, True),
            (
                "finite type entry",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                True,
            ),
            (
                "cofinite type entry",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                True,
            ),
            (
                "finite default",
                _state_set({}, FiniteCofiniteSet.of({""})),
                True,
            ),
            (
                "everything except one type",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of(set())},
                    FiniteCofiniteSet.all_except(set()),
                ),
                True,
            ),
        ]
    )
    def test_bool(self, name: str, s: StateSet, expected: bool) -> None:
        self.assertEqual(bool(s), expected, repr(s))

    @parameterized.expand(
        [
            ("nothing", _NOTHING, (EventTypes.Member, "@alicia:test"), False),
            ("everything", _EVERYTHING, (EventTypes.Member, "@alicia:test"), True),
            (
                "finite type entry, present",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                (EventTypes.Member, "@alicia:test"),
                True,
            ),
            (
                "finite type entry, absent",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                (EventTypes.Member, "@wombat:test"),
                False,
            ),
            (
                "cofinite type entry, excluded",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                (EventTypes.Member, "@alicia:test"),
                False,
            ),
            (
                "cofinite type entry, not excluded",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                (EventTypes.Member, "@wombat:test"),
                True,
            ),
            (
                "other type falls back to default, absent",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                (EventTypes.Create, ""),
                False,
            ),
            (
                "other type falls back to default, present",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                (EventTypes.Create, ""),
                True,
            ),
            (
                "type entry overrides default",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of(set())},
                    FiniteCofiniteSet.all_except(set()),
                ),
                (EventTypes.Member, "@alicia:test"),
                False,
            ),
        ]
    )
    def test_contains(
        self, name: str, s: StateSet, needle: tuple[str, str], expected: bool
    ) -> None:
        self.assertEqual(needle in s, expected, f"{needle} ∈ {s!r}")

    @parameterized.expand(
        [
            ("nothing", _NOTHING, _EVERYTHING),
            ("everything", _EVERYTHING, _NOTHING),
            (
                "finite type entry",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
            ),
            (
                "cofinite type entry, finite default",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.all_except({""}),
                ),
            ),
        ]
    )
    def test_invert(self, name: str, s: StateSet, expected: StateSet) -> None:
        self.assertEqual(~s, expected, f"~{s!r}")

    @parameterized.expand(
        [
            ("nothing ∩ nothing", _NOTHING, _NOTHING, _NOTHING),
            ("everything ∩ everything", _EVERYTHING, _EVERYTHING, _EVERYTHING),
            ("everything ∩ nothing", _EVERYTHING, _NOTHING, _NOTHING),
            (
                "everything ∩ mixed",
                _EVERYTHING,
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
            (
                "finite ∩ finite, disjoint types",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Create: FiniteCofiniteSet.of({""})},
                    FiniteCofiniteSet.of(set()),
                ),
                _NOTHING,
            ),
            (
                "finite ∩ finite, same type",
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@alicia:test", "@wombat:test"}
                        )
                    },
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@wombat:test", "@bettina:test"}
                        )
                    },
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@wombat:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "cofinite ∩ finite, same type",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@alicia:test", "@wombat:test"}
                        )
                    },
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@wombat:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "type entry ∩ default: result equal to default is dropped",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
                _state_set({}, FiniteCofiniteSet.of({""})),
                _state_set({}, FiniteCofiniteSet.of({""})),
            ),
            (
                "x ∩ ~x",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except({""}),
                ),
                _NOTHING,
            ),
        ]
    )
    def test_and(self, name: str, a: StateSet, b: StateSet, expected: StateSet) -> None:
        """
        Tests `StateSet.__and__`, in both directions
        (as it should be commutative).
        """
        self.assertEqual(a & b, expected, f"{a!r} ∩ {b!r}")
        self.assertEqual(b & a, expected, f"{b!r} ∩ {a!r}")

    @parameterized.expand(
        [
            ("nothing ∪ nothing", _NOTHING, _NOTHING, _NOTHING),
            ("everything ∪ everything", _EVERYTHING, _EVERYTHING, _EVERYTHING),
            ("everything ∪ nothing", _EVERYTHING, _NOTHING, _EVERYTHING),
            (
                "everything ∪ mixed",
                _EVERYTHING,
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _EVERYTHING,
            ),
            (
                "nothing ∪ mixed",
                _NOTHING,
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
            (
                "finite ∪ finite, disjoint types",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Create: FiniteCofiniteSet.of({""})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"}),
                        EventTypes.Create: FiniteCofiniteSet.of({""}),
                    },
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "finite ∪ finite, same type",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@wombat:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@alicia:test", "@wombat:test"}
                        )
                    },
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "type entry ∪ default",
                _state_set({}, FiniteCofiniteSet.of({""})),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"", "@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
            (
                "cofinite ∪ finite, same type: result equal to default is dropped",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _EVERYTHING,
            ),
            (
                "x ∪ ~x",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except({""}),
                ),
                _EVERYTHING,
            ),
        ]
    )
    def test_or(self, name: str, a: StateSet, b: StateSet, expected: StateSet) -> None:
        """
        Tests `StateSet.__or__`, in both directions
        (as it should be commutative).
        """
        self.assertEqual(a | b, expected, f"{a!r} ∪ {b!r}")
        self.assertEqual(b | a, expected, f"{b!r} ∪ {a!r}")

    @parameterized.expand(
        [
            ("nothing − nothing", _NOTHING, _NOTHING, _NOTHING),
            ("everything − everything", _EVERYTHING, _EVERYTHING, _NOTHING),
            ("everything − nothing", _EVERYTHING, _NOTHING, _EVERYTHING),
            ("nothing − everything", _NOTHING, _EVERYTHING, _NOTHING),
            (
                "x − x",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                _NOTHING,
            ),
            (
                "everything − concrete pair",
                _EVERYTHING,
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
            ),
            (
                "everything − all non-member state",
                _EVERYTHING,
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of(set())},
                    FiniteCofiniteSet.all_except(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "finite − finite, same type",
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of(
                            {"@alicia:test", "@wombat:test"}
                        )
                    },
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@wombat:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "finite − finite, disjoint types",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Create: FiniteCofiniteSet.of({""})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "wildcard state key − concrete pair",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except(set())},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "default − type entry",
                _state_set({}, FiniteCofiniteSet.of({""})),
                _state_set(
                    {EventTypes.Create: FiniteCofiniteSet.of({""})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set(
                    {EventTypes.Create: FiniteCofiniteSet.of(set())},
                    FiniteCofiniteSet.of({""}),
                ),
            ),
            (
                "type entry − default",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test", ""})},
                    FiniteCofiniteSet.of(set()),
                ),
                _state_set({}, FiniteCofiniteSet.of({""})),
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
            ),
            (
                "cofinite default − cofinite default",
                _state_set({}, FiniteCofiniteSet.all_except({""})),
                _state_set({}, FiniteCofiniteSet.all_except({"@alicia:test"})),
                _state_set({}, FiniteCofiniteSet.of({"@alicia:test"})),
            ),
        ]
    )
    def test_sub(self, name: str, a: StateSet, b: StateSet, expected: StateSet) -> None:
        """
        Tests `StateSet.__sub__`.
        """
        self.assertEqual(a - b, expected, f"{a!r} − {b!r}")
        # The difference should never overlap with the subtrahend
        self.assertFalse((a - b) & b, f"({a!r} − {b!r}) ∩ {b!r}")

    @parameterized.expand(
        [
            ("nothing", _NOTHING, StateFilter.none()),
            ("everything", _EVERYTHING, StateFilter.all()),
            (
                "finite type entries: exact",
                _state_set(
                    {
                        EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"}),
                        EventTypes.Create: FiniteCofiniteSet.of({""}),
                    },
                    FiniteCofiniteSet.of(set()),
                ),
                StateFilter.freeze(
                    {EventTypes.Member: {"@alicia:test"}, EventTypes.Create: {""}},
                    include_others=False,
                ),
            ),
            (
                "everything except one type: exact",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of(set())},
                    FiniteCofiniteSet.all_except(set()),
                ),
                _ALL_NON_MEMBER_STATE_FILTER,
            ),
            (
                "finite type entry, everything else: exact",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
                StateFilter.freeze(
                    {EventTypes.Member: {"@alicia:test"}}, include_others=True
                ),
            ),
            (
                "cofinite type entry: over-approximated as wildcard",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.of(set()),
                ),
                StateFilter.freeze({EventTypes.Member: None}, include_others=False),
            ),
            (
                "cofinite type entry, everything else: over-approximated as all",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.all_except({"@alicia:test"})},
                    FiniteCofiniteSet.all_except(set()),
                ),
                StateFilter.all(),
            ),
            (
                "finite default: over-approximated as all others",
                _state_set(
                    {EventTypes.Member: FiniteCofiniteSet.of({"@alicia:test"})},
                    FiniteCofiniteSet.of({""}),
                ),
                StateFilter.freeze(
                    {EventTypes.Member: {"@alicia:test"}}, include_others=True
                ),
            ),
        ]
    )
    def test_to_approx_state_filter(
        self, name: str, s: StateSet, expected: StateFilter
    ) -> None:
        self.assertEqual(s.to_approx_state_filter(), expected, repr(s))
