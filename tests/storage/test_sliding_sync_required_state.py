#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
#
import unittest as stdlib_unittest

from immutabledict import immutabledict
from parameterized.parameterized import parameterized

from synapse.api.constants import EventTypes
from synapse.storage.databases.main.sliding_sync import (
    RequiredStateConfigDB,
    required_state_config_from_legacy_json,
    required_state_config_to_legacy_json,
)
from synapse.types import UserID
from synapse.types.collections import FiniteCofiniteSet
from synapse.types.handlers.sliding_sync import RequiredStateConfig
from synapse.types.state import StateSet

USER_ID = "@alice:example.com"


class RequiredStateConfigDBTestCase(stdlib_unittest.TestCase):
    def _round_trip(self, config: RequiredStateConfig) -> None:
        """
        Helper to round-trip some required_state config through the v4 Sync storage path.
        """
        serialised = RequiredStateConfigDB.from_config(config).model_dump_json()
        parsed = RequiredStateConfigDB.model_validate_json(serialised).to_config()
        self.assertEqual(parsed, config)

    @parameterized.expand(
        (
            ("no state", StateSet.NONE),
            ("all state", StateSet.ALL),
            ("all non-member state", StateSet.ALL_NON_MEMBER),
            (
                "cofinite state",
                StateSet(
                    state_keys_by_type=immutabledict(
                        {
                            EventTypes.Member: FiniteCofiniteSet.all_except([USER_ID]),
                            EventTypes.Name: FiniteCofiniteSet.of([""]),
                        }
                    ),
                    state_keys_for_other_types=FiniteCofiniteSet.of(["x", "y"]),
                ),
            ),
        )
    )
    def test_round_trip(self, _name: str, static_set: StateSet) -> None:
        """
        Test that config round-trips through the database conversion step.
        """
        self._round_trip(
            RequiredStateConfig(static_set=static_set, add_lazy_members=False)
        )
        self._round_trip(
            RequiredStateConfig(static_set=static_set, add_lazy_members=True)
        )


class LegacyRequiredStateTestCase(stdlib_unittest.TestCase):
    def _round_trip(self, config: RequiredStateConfig) -> None:
        """
        Helper to round-trip some required_state config through the legacy (old-draft MSC4186)
        storage path.
        """
        legacy_json = required_state_config_to_legacy_json(config)
        self.assertEqual(
            required_state_config_from_legacy_json(
                legacy_json, UserID.from_string(USER_ID)
            ),
            config,
        )

    @parameterized.expand(
        (
            ("no state", StateSet.NONE),
            (
                "mixed state",
                StateSet.from_pairs(
                    [
                        (EventTypes.Name, ""),
                        (EventTypes.Member, USER_ID),
                        ("m.space.child", None),
                        (None, "k"),
                    ]
                ),
            ),
        )
    )
    def test_round_trip(self, _name: str, static_set: StateSet) -> None:
        """
        Test that config round-trips through the database conversion step.
        """
        self._round_trip(
            RequiredStateConfig(static_set=static_set, add_lazy_members=False)
        )
        self._round_trip(
            RequiredStateConfig(static_set=static_set, add_lazy_members=True)
        )

    def test_all_state_round_trip(self) -> None:
        """
        Test that 'all state' round-trips through the database conversion step.
        """
        self._round_trip(
            RequiredStateConfig(static_set=StateSet.ALL, add_lazy_members=False)
        )

    def test_all_state_drops_lazy_members(self) -> None:
        """
        Lazy-loading members is meaningless when all state is requested,
        so `["*", "*"]` drops `$LAZY` when parsed.
        """
        legacy_json = required_state_config_to_legacy_json(
            RequiredStateConfig(static_set=StateSet.ALL, add_lazy_members=True)
        )
        self.assertEqual(
            required_state_config_from_legacy_json(
                legacy_json, UserID.from_string(USER_ID)
            ),
            RequiredStateConfig(static_set=StateSet.ALL, add_lazy_members=False),
        )

    def test_legacy_me_is_substituted(self) -> None:
        """
        Older Synapse versions stored the special marker value `$ME`
        without converting it for storage.
        """
        legacy_json = '[["m.room.member","$ME"],["m.room.member","$LAZY"]]'
        self.assertEqual(
            required_state_config_from_legacy_json(
                legacy_json, UserID.from_string(USER_ID)
            ),
            RequiredStateConfig(
                static_set=StateSet.from_pairs([(EventTypes.Member, USER_ID)]),
                add_lazy_members=True,
            ),
        )

    def test_cofinite_not_representable(self) -> None:
        """
        Converting a cofinite state set to the legacy storage format is not possible.
        (This state set was not representible over the old-draft MSC4186 API.)
        """
        with self.assertRaises(ValueError):
            required_state_config_to_legacy_json(
                RequiredStateConfig(
                    static_set=StateSet(
                        state_keys_by_type=immutabledict(
                            {EventTypes.Member: FiniteCofiniteSet.all_except([USER_ID])}
                        ),
                        state_keys_for_other_types=FiniteCofiniteSet.NONE,
                    ),
                    add_lazy_members=False,
                )
            )
