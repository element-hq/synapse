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

"""State deltas between groups that remove keys."""

from twisted.internet.testing import MemoryReactor

from synapse.api.constants import EventTypes, Membership
from synapse.api.room_versions import RoomVersions
from synapse.events.snapshot import UnpersistedEventContext
from synapse.server import HomeServer
from synapse.state import _StateCacheEntry
from synapse.util.clock import Clock

from tests.test_utils.event_injection import (
    create_event,
    inject_event,
    inject_member_event,
)
from tests.unittest import HomeserverTestCase

ROOM_ID = "!room:test"
ALICE = "@alice:test"
BOB = "@bob:other"
BOB_KEY = (EventTypes.Member, BOB)


class StateDeltaRemovalsTestCase(HomeserverTestCase):
    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.storage = hs.get_storage_controllers()
        self.get_success(
            hs.get_datastores().main.store_room(
                ROOM_ID,
                room_creator_user_id=ALICE,
                is_public=True,
                room_version=RoomVersions.V1,
            )
        )

        # A room where a user on another server is joined. `with_bob` is the
        # state group after that join, `without_bob` the same state with the
        # membership removed.
        self.get_success(
            inject_event(
                hs,
                room_id=ROOM_ID,
                type=EventTypes.Create,
                state_key="",
                sender=ALICE,
                content={"creator": ALICE},
            )
        )
        self.alice_join = self.get_success(
            inject_member_event(hs, ROOM_ID, ALICE, Membership.JOIN)
        )
        self.bob_join = self.get_success(
            inject_member_event(hs, ROOM_ID, BOB, Membership.JOIN)
        )
        self.with_bob = self.get_success(
            self.storage.state.get_state_group_for_events([self.bob_join.event_id])
        )[self.bob_join.event_id]
        self.without_bob = self.get_success(
            self.storage.state.store_state_group(
                "$test", ROOM_ID, self.with_bob, {BOB_KEY: None}, None
            )
        )

    def test_persist_uses_delta_with_removal(self) -> None:
        """Persisting an event whose context carries a delta that removes a key
        removes that key from current state."""
        # A message with a single prev event skips the state calculation, so
        # give it two, as if it merges two forks.
        event, _ = self.get_success(
            create_event(
                self.hs,
                prev_event_ids=[self.bob_join.event_id, self.alice_join.event_id],
                room_id=ROOM_ID,
                type="m.test",
                sender=ALICE,
                content={},
            )
        )
        context = self.get_success(
            UnpersistedEventContext(
                storage=self.storage,
                state_group_before_event=self.without_bob,
                state_group_after_event=None,
                state_delta_due_to_event={},
                prev_group_for_state_group_before_event=self.with_bob,
                delta_ids_to_state_group_before_event={BOB_KEY: None},
                partial_state=False,
            ).persist(event)
        )
        assert self.storage.persistence is not None
        self.get_success(self.storage.persistence.persist_event(event, context))

        current_state = self.get_success(
            self.storage.state.get_current_state_ids(ROOM_ID)
        )
        self.assertNotIn(BOB_KEY, current_state)
        self.assertIn((EventTypes.Member, ALICE), current_state)

    def test_joined_hosts_with_removal(self) -> None:
        """The joined hosts cache treats a removed membership as not joined."""
        hosts = self.get_success(
            self.storage.state.get_joined_hosts(
                ROOM_ID, _StateCacheEntry(state=None, state_group=self.with_bob)
            )
        )
        self.assertEqual(hosts, {"test", "other"})

        # The cache now holds `with_bob`, so this entry is worked out from the
        # delta.
        hosts = self.get_success(
            self.storage.state.get_joined_hosts(
                ROOM_ID,
                _StateCacheEntry(
                    state=None,
                    state_group=self.without_bob,
                    prev_group=self.with_bob,
                    delta_ids={BOB_KEY: None},
                ),
            )
        )
        self.assertEqual(hosts, {"test"})
