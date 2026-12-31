#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2023 New Vector, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
# Originally licensed under the Apache License, Version 2.0:
# <http://www.apache.org/licenses/LICENSE-2.0>.
#
# [This file includes modifications made by New Vector Limited]
#
#
from http import HTTPStatus
from typing import Collection, ContextManager, Sequence, cast
from unittest.mock import AsyncMock, Mock, patch

from parameterized import parameterized, parameterized_class

from twisted.internet import defer
from twisted.internet.testing import MemoryReactor

from synapse.api.constants import (
    AccountDataTypes,
    EventTypes,
    JoinRules,
    Membership,
    ProfileFields,
)
from synapse.api.errors import Codes, ResourceLimitError
from synapse.api.filtering import FilterCollection, Filtering
from synapse.api.room_versions import RoomVersion, RoomVersions
from synapse.events import EventBase, make_event_from_dict
from synapse.events.snapshot import EventContext
from synapse.handlers.sync import (
    LAZY_LOADED_MEMBERS_CACHE_MAX_SIZE,
    LAZY_LOADED_PROFILE_FIELDS_CACHE_MAX_AGE,
    LazyLoadedMembersCache,
    SyncConfig,
    SyncRequestKey,
    SyncResult,
    TimelineBatch,
)
from synapse.rest import admin
from synapse.rest.client import knock, login, room
from synapse.server import HomeServer
from synapse.types import (
    JsonDict,
    JsonValue,
    MultiWriterStreamToken,
    RoomStreamToken,
    StreamKeyType,
    StreamToken,
    UserID,
    create_requester,
)
from synapse.util.clock import Clock
from synapse.util.duration import Duration

import tests.unittest
import tests.utils
from tests.test_utils.event_builders import make_test_pdu_event
from tests.test_utils.event_injection import (
    inject_member_event,
    mark_event_as_partial_state,
)
from tests.unittest import override_config

_request_key = 0


def generate_request_key() -> SyncRequestKey:
    global _request_key
    _request_key += 1
    return ("request_key", _request_key)


@parameterized_class(
    ("use_state_after",),
    [
        (True,),
        (False,),
    ],
    class_name_func=lambda cls,
    num,
    params_dict: f"{cls.__name__}_{'state_after' if params_dict['use_state_after'] else 'state'}",
)
class SyncTestCase(tests.unittest.HomeserverTestCase):
    """Tests Sync Handler."""

    use_state_after: bool

    servlets = [
        admin.register_servlets,
        knock.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.sync_handler = self.hs.get_sync_handler()
        self.store = self.hs.get_datastores().main

        # AuthBlocking reads from the hs' config on initialization. We need to
        # modify its config instead of the hs'
        self.auth_blocking = self.hs.get_auth_blocking()

    def test_wait_for_sync_for_user_auth_blocking(self) -> None:
        user_id1 = "@user1:test"
        user_id2 = "@user2:test"
        sync_config = generate_sync_config(
            user_id1, use_state_after=self.use_state_after
        )
        requester = create_requester(user_id1)

        self.reactor.advance(100)  # So we get not 0 time
        self.auth_blocking._limit_usage_by_mau = True
        self.auth_blocking._max_mau_value = 1

        # Check that the happy case does not throw errors
        self.get_success(self.store.upsert_monthly_active_user(user_id1))
        self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config,
                request_key=generate_request_key(),
            )
        )

        # Test that global lock works
        self.auth_blocking._hs_disabled = True
        e = self.get_failure(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config,
                request_key=generate_request_key(),
            ),
            ResourceLimitError,
        )
        self.assertEqual(e.value.errcode, Codes.RESOURCE_LIMIT_EXCEEDED)

        self.auth_blocking._hs_disabled = False

        sync_config = generate_sync_config(
            user_id2, use_state_after=self.use_state_after
        )
        requester = create_requester(user_id2)

        e = self.get_failure(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config,
                request_key=generate_request_key(),
            ),
            ResourceLimitError,
        )
        self.assertEqual(e.value.errcode, Codes.RESOURCE_LIMIT_EXCEEDED)

    def test_unknown_room_version(self) -> None:
        """
        A room with an unknown room version should not break sync (and should be excluded).
        """
        inviter = self.register_user("creator", "pass", admin=True)
        inviter_tok = self.login("@creator:test", "pass")

        user = self.register_user("user", "pass")
        tok = self.login("user", "pass")

        # Do an initial sync on a different device.
        requester = create_requester(user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user, device_id="dev", use_state_after=self.use_state_after
                ),
                request_key=generate_request_key(),
            )
        )

        # Create a room as the user.
        joined_room = self.helper.create_room_as(user, tok=tok)

        # Invite the user to the room as someone else.
        invite_room = self.helper.create_room_as(inviter, tok=inviter_tok)
        self.helper.invite(invite_room, targ=user, tok=inviter_tok)

        knock_room = self.helper.create_room_as(
            inviter, room_version=RoomVersions.V7.identifier, tok=inviter_tok
        )
        self.helper.send_state(
            knock_room,
            EventTypes.JoinRules,
            {"join_rule": JoinRules.KNOCK},
            tok=inviter_tok,
        )
        channel = self.make_request(
            "POST",
            "/_matrix/client/r0/knock/%s" % (knock_room,),
            b"{}",
            tok,
        )
        self.assertEqual(200, channel.code, channel.result)

        # The rooms should appear in the sync response.
        result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user, use_state_after=self.use_state_after
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertIn(joined_room, [r.room_id for r in result.joined])
        self.assertIn(invite_room, [r.room_id for r in result.invited])
        self.assertIn(knock_room, [r.room_id for r in result.knocked])

        # Test a incremental sync (by providing a since_token).
        result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user, device_id="dev", use_state_after=self.use_state_after
                ),
                request_key=generate_request_key(),
                since_token=initial_result.next_batch,
            )
        )
        self.assertIn(joined_room, [r.room_id for r in result.joined])
        self.assertIn(invite_room, [r.room_id for r in result.invited])
        self.assertIn(knock_room, [r.room_id for r in result.knocked])

        # Poke the database and update the room version to an unknown one.
        for room_id in (joined_room, invite_room, knock_room):
            self.get_success(
                self.hs.get_datastores().main.db_pool.simple_update(
                    "rooms",
                    keyvalues={"room_id": room_id},
                    updatevalues={"room_version": "unknown-room-version"},
                    desc="updated-room-version",
                )
            )

        # Blow away caches (supported room versions can only change due to a restart).
        self.store.get_rooms_for_user.invalidate_all()
        self.store._get_rooms_for_local_user_where_membership_is_inner.invalidate_all()
        self.store._get_event_cache.clear()
        self.store._event_ref.clear()

        # The rooms should be excluded from the sync response.
        # Get a new request key.
        result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user, use_state_after=self.use_state_after
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertNotIn(joined_room, [r.room_id for r in result.joined])
        self.assertNotIn(invite_room, [r.room_id for r in result.invited])
        self.assertNotIn(knock_room, [r.room_id for r in result.knocked])

        # The rooms should also not be in an incremental sync.
        result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user, device_id="dev", use_state_after=self.use_state_after
                ),
                request_key=generate_request_key(),
                since_token=initial_result.next_batch,
            )
        )
        self.assertNotIn(joined_room, [r.room_id for r in result.joined])
        self.assertNotIn(invite_room, [r.room_id for r in result.invited])
        self.assertNotIn(knock_room, [r.room_id for r in result.knocked])

    def test_ban_wins_race_with_join(self) -> None:
        """Rooms shouldn't appear under "joined" if a join loses a race to a ban.

        A complicated edge case. Imagine the following scenario:

        * you attempt to join a room
        * racing with that is a ban which comes in over federation, which ends up with
          an earlier stream_ordering than the join.
        * you get a sync response with a sync token which is _after_ the ban, but before
          the join
        * now your join lands; it is a valid event because its `prev_event`s predate the
          ban, but will not make it into current_state_events (because bans win over
          joins in state res, essentially).
        * When we do a sync from the incremental sync, the only event in the timeline
          is your join ... and yet you aren't joined.

        The ban coming in over federation isn't crucial for this behaviour; the key
        requirements are:
        1. the homeserver generates a join event with prev_events that precede the ban
           (so that it passes the "are you banned" test)
        2. the join event has a stream_ordering after that of the ban.

        We use monkeypatching to artificially trigger condition (1).
        """
        # A local user Alice creates a room.
        owner = self.register_user("alice", "password")
        owner_tok = self.login(owner, "password")
        room_id = self.helper.create_room_as(owner, is_public=True, tok=owner_tok)

        # Do a sync as Alice to get the latest event in the room.
        alice_sync_result: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(owner),
                generate_sync_config(owner, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        self.assertEqual(len(alice_sync_result.joined), 1)
        self.assertEqual(alice_sync_result.joined[0].room_id, room_id)
        last_room_creation_event_id = (
            alice_sync_result.joined[0].timeline.events[-1].event.event_id
        )

        # Eve, a ne'er-do-well, registers.
        eve = self.register_user("eve", "password")
        eve_token = self.login(eve, "password")

        # Alice preemptively bans Eve.
        self.helper.ban(room_id, owner, eve, tok=owner_tok)

        # Eve syncs.
        eve_requester = create_requester(eve)
        eve_sync_config = generate_sync_config(
            eve, use_state_after=self.use_state_after
        )
        eve_sync_after_ban: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                eve_requester,
                eve_sync_config,
                request_key=generate_request_key(),
            )
        )

        # Sanity check this sync result. We shouldn't be joined to the room.
        self.assertEqual(eve_sync_after_ban.joined, [])

        # Eve tries to join the room. We monkey patch the internal logic which selects
        # the prev_events used when creating the join event, such that the ban does not
        # precede the join.
        with self._patch_get_latest_events([last_room_creation_event_id]):
            self.helper.join(
                room_id,
                eve,
                tok=eve_token,
                # Previously, this join would succeed but now we expect it to fail at
                # this point. The rest of the test is for the case when this used to
                # succeed.
                expect_code=HTTPStatus.FORBIDDEN,
            )

        # Eve makes a second, incremental sync.
        eve_incremental_sync_after_join: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                eve_requester,
                eve_sync_config,
                request_key=generate_request_key(),
                since_token=eve_sync_after_ban.next_batch,
            )
        )
        # Eve should not see herself as joined to the room.
        self.assertEqual(eve_incremental_sync_after_join.joined, [])

        # If we did a third initial sync, we should _still_ see eve is not joined to the room.
        eve_initial_sync_after_join: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                eve_requester,
                eve_sync_config,
                request_key=generate_request_key(),
                since_token=None,
            )
        )
        self.assertEqual(eve_initial_sync_after_join.joined, [])

    def test_state_includes_changes_on_forks(self) -> None:
        """State changes that happen on a fork of the DAG must be included in `state`

        Given the following DAG:

             E1
           ↗    ↖
          |      S2
          |      ↑
        --|------|----
          |      |
          E3     |
           ↖    /
             E4

        ... and a filter that means we only return 2 events, represented by the dashed
        horizontal line: `S2` must be included in the `state` section.
        """
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)
        room_id = self.helper.create_room_as(alice, is_public=True, tok=alice_tok)

        # Do an initial sync as Alice to get a known starting point.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        last_room_creation_event_id = (
            initial_sync_result.joined[0].timeline.events[-1].event.event_id
        )

        # Send a state event, and a regular event, both using the same prev ID
        with self._patch_get_latest_events([last_room_creation_event_id]):
            s2_event = self.helper.send_state(room_id, "s2", {}, tok=alice_tok)[
                "event_id"
            ]
            e3_event = self.helper.send(room_id, "e3", tok=alice_tok)["event_id"]

        # Send a final event, joining the two branches of the dag
        e4_event = self.helper.send(room_id, "e4", tok=alice_tok)["event_id"]

        # do an incremental sync, with a filter that will ensure we only get two of
        # the three new events.
        incremental_sync = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(
                        self.hs, {"room": {"timeline": {"limit": 2}}}
                    ),
                    use_state_after=self.use_state_after,
                ),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The state event should appear in the 'state' section of the response.
        room_sync = incremental_sync.joined[0]
        self.assertEqual(room_sync.room_id, room_id)
        self.assertTrue(room_sync.timeline.limited)
        self.assertEqual(
            [e.event.event_id for e in room_sync.timeline.events],
            [e3_event, e4_event],
        )
        self.assertEqual(
            [e.event_id for e in room_sync.state.values()],
            [s2_event],
        )

    def test_state_includes_changes_on_forks_when_events_excluded(self) -> None:
        """A variation on the previous test, but where one event is filtered

        The DAG is the same as the previous test, but E4 is excluded by the filter.

             E1
           ↗    ↖
          |      S2
          |      ↑
        --|------|----
          |      |
          E3     |
           ↖    /
            (E4)

        """

        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)
        room_id = self.helper.create_room_as(alice, is_public=True, tok=alice_tok)

        # Do an initial sync as Alice to get a known starting point.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        last_room_creation_event_id = (
            initial_sync_result.joined[0].timeline.events[-1].event.event_id
        )

        # Send a state event, and a regular event, both using the same prev ID
        with self._patch_get_latest_events([last_room_creation_event_id]):
            s2_event = self.helper.send_state(room_id, "s2", {}, tok=alice_tok)[
                "event_id"
            ]
            e3_event = self.helper.send(room_id, "e3", tok=alice_tok)["event_id"]

        # Send a final event, joining the two branches of the dag
        self.helper.send(room_id, "e4", type="not_a_normal_message", tok=alice_tok)[
            "event_id"
        ]

        # do an incremental sync, with a filter that will only return E3, excluding S2
        # and E4.
        incremental_sync = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(
                        self.hs,
                        {
                            "room": {
                                "timeline": {
                                    "limit": 1,
                                    "not_types": ["not_a_normal_message"],
                                }
                            }
                        },
                    ),
                    use_state_after=self.use_state_after,
                ),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The state event should appear in the 'state' section of the response.
        room_sync = incremental_sync.joined[0]
        self.assertEqual(room_sync.room_id, room_id)
        self.assertTrue(room_sync.timeline.limited)
        self.assertEqual(
            [e.event.event_id for e in room_sync.timeline.events],
            [e3_event],
        )
        self.assertEqual(
            [e.event_id for e in room_sync.state.values()],
            [s2_event],
        )

    def test_state_includes_changes_on_long_lived_forks(self) -> None:
        """State changes that happen on a fork of the DAG must be included in `state`

        Given the following DAG:

             E1
           ↗    ↖
          |      S2
          |      ↑
        --|------|----
          E3     |
        --|------|----
          |      E4
          |      |

        ... and a filter that means we only return 1 event, represented by the dashed
        horizontal lines: `S2` must be included in the `state` section on the second sync.

        When `use_state_after` is enabled, then we expect to see `s2` in the first sync.
        """
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)
        room_id = self.helper.create_room_as(alice, is_public=True, tok=alice_tok)

        # Do an initial sync as Alice to get a known starting point.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        last_room_creation_event_id = (
            initial_sync_result.joined[0].timeline.events[-1].event.event_id
        )

        # Send a state event, and a regular event, both using the same prev ID
        with self._patch_get_latest_events([last_room_creation_event_id]):
            s2_event = self.helper.send_state(room_id, "s2", {}, tok=alice_tok)[
                "event_id"
            ]
            e3_event = self.helper.send(room_id, "e3", tok=alice_tok)["event_id"]

        # Do an incremental sync, this will return E3 but *not* S2 at this
        # point.
        incremental_sync = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(
                        self.hs, {"room": {"timeline": {"limit": 1}}}
                    ),
                    use_state_after=self.use_state_after,
                ),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )
        room_sync = incremental_sync.joined[0]
        self.assertEqual(room_sync.room_id, room_id)
        self.assertTrue(room_sync.timeline.limited)
        self.assertEqual(
            [e.event.event_id for e in room_sync.timeline.events],
            [e3_event],
        )

        if self.use_state_after:
            # When using `state_after` we get told about s2 immediately
            self.assertEqual(
                [e.event_id for e in room_sync.state.values()],
                [s2_event],
            )
        else:
            self.assertEqual(
                [e.event_id for e in room_sync.state.values()],
                [],
            )

        # Now send another event that points to S2, but not E3.
        with self._patch_get_latest_events([s2_event]):
            e4_event = self.helper.send(room_id, "e4", tok=alice_tok)["event_id"]

        # Doing an incremental sync should return S2 in state.
        incremental_sync = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(
                        self.hs, {"room": {"timeline": {"limit": 1}}}
                    ),
                    use_state_after=self.use_state_after,
                ),
                request_key=generate_request_key(),
                since_token=incremental_sync.next_batch,
            )
        )
        room_sync = incremental_sync.joined[0]
        self.assertEqual(room_sync.room_id, room_id)
        self.assertFalse(room_sync.timeline.limited)
        self.assertEqual(
            [e.event.event_id for e in room_sync.timeline.events],
            [e4_event],
        )

        if self.use_state_after:
            # When using `state_after` we got told about s2 previously, so we
            # don't again.
            self.assertEqual(
                [e.event_id for e in room_sync.state.values()],
                [],
            )
        else:
            self.assertEqual(
                [e.event_id for e in room_sync.state.values()],
                [s2_event],
            )

    def test_state_includes_changes_on_ungappy_syncs(self) -> None:
        """Test `state` where the sync is not gappy.

        We start with a DAG like this:

             E1
           ↗    ↖
          |      S2
          |
        --|---
          |
          E3

        ... and initialsync with `limit=1`, represented by the horizontal dashed line.
        At this point, we do not expect S2 to appear in the response at all (since
        it is excluded from the timeline by the `limit`, and the state is based on the
        state after the most recent event before the sync token (E3), which doesn't
        include S2.

        Now more events arrive, and we do an incremental sync:

             E1
           ↗    ↖
          |      S2
          |      ↑
          E3     |
          ↑      |
        --|------|----
          |      |
          E4     |
           ↖    /
             E5

        This is the last chance for us to tell the client about S2, so it *must* be
        included in the response.

        When `use_state_after` is enabled, then we expect to see `s2` in the first sync.
        """
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)
        room_id = self.helper.create_room_as(alice, is_public=True, tok=alice_tok)

        # Do an initial sync to get a known starting point.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        last_room_creation_event_id = (
            initial_sync_result.joined[0].timeline.events[-1].event.event_id
        )

        # Send a state event, and a regular event, both using the same prev ID
        with self._patch_get_latest_events([last_room_creation_event_id]):
            s2_event = self.helper.send_state(room_id, "s2", {}, tok=alice_tok)[
                "event_id"
            ]
            e3_event = self.helper.send(room_id, "e3", tok=alice_tok)["event_id"]

        # Another initial sync, with limit=1
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(
                        self.hs, {"room": {"timeline": {"limit": 1}}}
                    ),
                    use_state_after=self.use_state_after,
                ),
                request_key=generate_request_key(),
            )
        )
        room_sync = initial_sync_result.joined[0]
        self.assertEqual(room_sync.room_id, room_id)
        self.assertEqual(
            [e.event.event_id for e in room_sync.timeline.events],
            [e3_event],
        )
        if self.use_state_after:
            # When using `state_after` we get told about s2 immediately
            self.assertIn(s2_event, [e.event_id for e in room_sync.state.values()])
        else:
            self.assertNotIn(s2_event, [e.event_id for e in room_sync.state.values()])

        # More events, E4 and E5
        with self._patch_get_latest_events([e3_event]):
            e4_event = self.helper.send(room_id, "e4", tok=alice_tok)["event_id"]
        e5_event = self.helper.send(room_id, "e5", tok=alice_tok)["event_id"]

        # Now incremental sync
        incremental_sync = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The state event should appear in the 'state' section of the response.
        room_sync = incremental_sync.joined[0]
        self.assertEqual(room_sync.room_id, room_id)
        self.assertFalse(room_sync.timeline.limited)
        self.assertEqual(
            [e.event.event_id for e in room_sync.timeline.events],
            [e4_event, e5_event],
        )

        if self.use_state_after:
            # When using `state_after` we got told about s2 previously, so we
            # don't again.
            self.assertEqual(
                [e.event_id for e in room_sync.state.values()],
                [],
            )
        else:
            self.assertEqual(
                [e.event_id for e in room_sync.state.values()],
                [s2_event],
            )

    @parameterized.expand(
        [
            (False, False),
            (True, False),
            (False, True),
            (True, True),
        ],
        name_func=lambda func, num, p: f"{func.__name__}_{p.args[0]}_{p.args[1]}",
    )
    def test_archived_rooms_do_not_include_state_after_leave(
        self, initial_sync: bool, empty_timeline: bool
    ) -> None:
        """If the user leaves the room, state changes that happen after they leave are not returned.

        We try with both a zero and a normal timeline limit,
        and we try both an initial sync and an incremental sync for both.
        """
        if empty_timeline and not initial_sync:
            # FIXME synapse doesn't return the room at all in this situation!
            self.skipTest("Synapse does not correctly handle this case")

        # Alice creates the room, and bob joins.
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")

        bob = self.register_user("bob", "password")
        bob_tok = self.login(bob, "password")
        bob_requester = create_requester(bob)

        room_id = self.helper.create_room_as(alice, is_public=True, tok=alice_tok)
        self.helper.join(room_id, bob, tok=bob_tok)

        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                bob_requester,
                generate_sync_config(bob, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )

        # Alice sends a message and a state
        before_message_event = self.helper.send(room_id, "before", tok=alice_tok)[
            "event_id"
        ]
        before_state_event = self.helper.send_state(
            room_id, "test_state", {"body": "before"}, tok=alice_tok
        )["event_id"]

        # Bob leaves
        leave_event = self.helper.leave(room_id, bob, tok=bob_tok)["event_id"]

        # Alice sends some more stuff
        self.helper.send(room_id, "after", tok=alice_tok)["event_id"]
        self.helper.send_state(room_id, "test_state", {"body": "after"}, tok=alice_tok)[
            "event_id"
        ]

        # And now, Bob resyncs.
        filter_dict: JsonDict = {"room": {"include_leave": True}}
        if empty_timeline:
            filter_dict["room"]["timeline"] = {"limit": 0}
        sync_room_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                bob_requester,
                generate_sync_config(
                    bob,
                    filter_collection=FilterCollection(self.hs, filter_dict),
                    use_state_after=self.use_state_after,
                ),
                request_key=generate_request_key(),
                since_token=None if initial_sync else initial_sync_result.next_batch,
            )
        ).archived[0]

        if empty_timeline:
            # The timeline should be empty
            self.assertEqual(sync_room_result.timeline.events, [])
        else:
            # The last three events in the timeline should be those leading up to the
            # leave
            self.assertEqual(
                [e.event.event_id for e in sync_room_result.timeline.events[-3:]],
                [before_message_event, before_state_event, leave_event],
            )

        if empty_timeline or self.use_state_after:
            # And the state should include the leave event...
            self.assertEqual(
                sync_room_result.state[("m.room.member", bob)].event_id, leave_event
            )
            # ... and the state change before he left.
            self.assertEqual(
                sync_room_result.state[("test_state", "")].event_id, before_state_event
            )
        else:
            # ... And the state should be empty
            self.assertEqual(sync_room_result.state, {})

    @parameterized.expand(
        [
            ("kick", Membership.LEAVE),
            ("ban", Membership.BAN),
        ]
    )
    def test_initial_sync_partial_state_departure(
        self, _: str, membership: str
    ) -> None:
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        bob = self.register_user("bob", "password")
        bob_tok = self.login(bob, "password")

        left_room = self.helper.create_room_as(bob, tok=bob_tok)
        self.helper.join(left_room, alice, tok=alice_tok)
        departure = self.helper.change_membership(
            left_room, bob, alice, membership, tok=bob_tok
        )["event_id"]
        self.get_success(mark_event_as_partial_state(self.hs, departure, left_room))

        invited_room = self.helper.create_room_as(bob, tok=bob_tok)
        invite = self.helper.invite(invited_room, bob, alice, tok=bob_tok)["event_id"]
        self.get_success(mark_event_as_partial_state(self.hs, invite, invited_room))

        for lazy in (True, False):
            with self.subTest(lazy_load_members=lazy):
                result = self.get_success(
                    self.sync_handler.wait_for_sync_for_user(
                        create_requester(alice),
                        generate_sync_config(
                            alice,
                            filter_collection=FilterCollection(
                                self.hs,
                                {"room": {"state": {"lazy_load_members": lazy}}},
                            ),
                            use_state_after=self.use_state_after,
                        ),
                        request_key=generate_request_key(),
                    )
                )
                self.assertEqual(
                    [(r.room_id, r.invite.event_id) for r in result.invited],
                    [(invited_room, invite)],
                )
                self.assertEqual(
                    [
                        (r.room_id, r.timeline.events[-1].event.event_id)
                        for r in result.archived
                    ],
                    [(left_room, departure)] if lazy else [],
                )

    def test_state_after_leave_last_local_user(self) -> None:
        """When the leaving user is the last local user in the room (causing the
        server to clear current_state_events), the leave event must still appear
        in state_after on an incremental sync.

        This is to make sure we play nicely with this behavior: When the server leaves a
        room, it will insert new rows with `event_id = null` into the
        `current_state_delta_stream` table for all current state.
        The leave gets no row of its own, only an `event_id = null` row for the
        leaving user's membership.

        Regression test for https://github.com/element-hq/synapse/issues/18793
        """
        if not self.use_state_after:
            self.skipTest("Only relevant for `state_after` (MSC4222)")

        # Alice is the sole local user. She creates a room and joins.
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)

        room_id = self.helper.create_room_as(alice, tok=alice_tok)

        # Sync up to get a since_token.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=True),
                request_key=generate_request_key(),
            )
        )
        # A state change before the leave, which has a delta of its own.
        topic_event = self.helper.send_state(
            room_id, "m.room.topic", {"topic": "before leaving"}, tok=alice_tok
        )["event_id"]

        # Alice leaves. She is the last local user, so the server clears
        # current_state_events for this room.
        leave_event = self.helper.leave(room_id, alice, tok=alice_tok)["event_id"]

        # Incremental sync with include_leave so we see the archived room.
        filter_dict: JsonDict = {"room": {"include_leave": True}}
        sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(self.hs, filter_dict),
                    use_state_after=True,
                ),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The room must appear in the archived section.
        self.assertEqual(len(sync_result.archived), 1)
        sync_room_result = sync_result.archived[0]
        self.assertEqual(sync_room_result.room_id, room_id)

        # state_after must include the leave membership event and the state
        # change that happened just before the leave, and nothing else (i.e.
        # not the entire cleared room state).
        self.assertEqual(
            {key: event.event_id for key, event in sync_room_result.state.items()},
            {
                ("m.room.member", alice): leave_event,
                ("m.room.topic", ""): topic_event,
            },
        )

    def test_state_after_leave_last_local_user_after_own_membership_change(
        self,
    ) -> None:
        """When the last local user changes their own membership event (e.g. their
        display name) and then leaves within the same incremental sync window, the
        leave event (not the earlier membership event) must appear in state_after.

        This is to make sure we play nicely with this behavior: When the server leaves a
        room, it will insert new rows with `event_id = null` into the
        `current_state_delta_stream` table for all current state.
        The user's membership then has a row for their display name change, followed
        by an `event_id = null` row, and none for their leave, so the earlier row must
        not be used.
        """
        if not self.use_state_after:
            self.skipTest("Only relevant for `state_after` (MSC4222)")

        # Alice is the sole local user. She creates a room and joins.
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)

        room_id = self.helper.create_room_as(alice, tok=alice_tok)

        # Sync up to get a since_token.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=True),
                request_key=generate_request_key(),
            )
        )

        # Alice changes her display name. This membership event has a delta of
        # its own for her `m.room.member` state key.
        self.helper.send_state(
            room_id,
            EventTypes.Member,
            {"membership": "join", "displayname": "Alice"},
            tok=alice_tok,
            state_key=alice,
        )

        # Alice leaves. She is the last local user, so the server clears
        # current_state_events for this room.
        leave_event = self.helper.leave(room_id, alice, tok=alice_tok)["event_id"]

        # Incremental sync. A newly left room is sent down in the archived section.
        sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=True),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The room must appear in the archived section.
        self.assertEqual(len(sync_result.archived), 1)
        sync_room_result = sync_result.archived[0]
        self.assertEqual(sync_room_result.room_id, room_id)

        # state_after must have Alice's leave, not her display name change.
        self.assertEqual(
            {key: event.event_id for key, event in sync_room_result.state.items()},
            {("m.room.member", alice): leave_event},
        )

    def test_state_after_leave_last_local_user_membership_filtered_from_timeline(
        self,
    ) -> None:
        """When the last local user leaves and their timeline filter excludes
        membership events, the leave event must still appear in state_after on an
        incremental sync.

        This is to make sure we play nicely with this behavior: When the server leaves a
        room, it will insert new rows with `event_id = null` into the
        `current_state_delta_stream` table for all current state.
        The leave has no row of its own, and the filter keeps it out of the timeline
        too.
        """
        if not self.use_state_after:
            self.skipTest("Only relevant for `state_after` (MSC4222)")

        # Alice is the sole local user. She creates a room and joins.
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)

        room_id = self.helper.create_room_as(alice, tok=alice_tok)

        # Sync up to get a since_token.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=True),
                request_key=generate_request_key(),
            )
        )

        # A message before the leave, so the filtered timeline isn't empty (a room
        # with nothing to send down is left out of the sync response).
        message_event = self.helper.send(room_id, "hello", tok=alice_tok)["event_id"]

        # Alice leaves. She is the last local user, so the server clears
        # current_state_events for this room.
        leave_event = self.helper.leave(room_id, alice, tok=alice_tok)["event_id"]

        # Incremental sync with a timeline filter that excludes membership events,
        # so the leave is not in the timeline.
        filter_dict: JsonDict = {
            "room": {"timeline": {"not_types": [EventTypes.Member]}}
        }
        sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(
                    alice,
                    filter_collection=FilterCollection(self.hs, filter_dict),
                    use_state_after=True,
                ),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The room must appear in the archived section, with only the message in
        # the timeline.
        self.assertEqual(len(sync_result.archived), 1)
        sync_room_result = sync_result.archived[0]
        self.assertEqual(sync_room_result.room_id, room_id)
        self.assertEqual(
            [event.event.event_id for event in sync_room_result.timeline.events],
            [message_event],
        )

        # state_after must still have Alice's leave.
        self.assertEqual(
            {key: event.event_id for key, event in sync_room_result.state.items()},
            {("m.room.member", alice): leave_event},
        )

    @parameterized.expand(
        [(True,), (False,)],
        name_func=lambda func, num, p: (
            f"{func.__name__}_{'existing' if p.args[0] else 'new'}_topic"
        ),
    )
    def test_state_after_leave_last_local_user_with_state_change_persisted_together(
        self, topic_existed: bool
    ) -> None:
        """When another state event is persisted in the same batch as the last local
        user's leave, both the leave and that state event must appear in state_after
        on an incremental sync, whether or not the room already had that state.

        This is to make sure we play nicely with this behavior: When the server leaves a
        room, it will insert new rows with `event_id = null` into the
        `current_state_delta_stream` table for all current state.
        Neither the leave nor the state event persisted with it gets a row of its own:
        the leave only gets the `event_id = null` row of the leaving user's membership,
        and the state event only gets one if the room already had that state, so the
        two cases are recovered differently.
        """
        if not self.use_state_after:
            self.skipTest("Only relevant for `state_after` (MSC4222)")

        # Alice is the sole local user. She creates a room and joins.
        alice = self.register_user("alice", "password")
        alice_tok = self.login(alice, "password")
        alice_requester = create_requester(alice)

        room_id = self.helper.create_room_as(alice, tok=alice_tok)
        if topic_existed:
            self.helper.send_state(
                room_id, EventTypes.Topic, {"topic": "before leaving"}, tok=alice_tok
            )

        # Sync up to get a since_token.
        initial_sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=True),
                request_key=generate_request_key(),
            )
        )

        # Alice sets the topic and leaves, with both events persisted in one batch.
        # She is the last local user, so the server clears current_state_events for
        # this room, and neither event gets a delta of its own.
        self.get_success(
            self.hs.get_event_creation_handler().create_and_send_new_client_events(
                requester=alice_requester,
                room_id=room_id,
                prev_event_id=None,
                event_dicts=[
                    {
                        "type": EventTypes.Topic,
                        "state_key": "",
                        "room_id": room_id,
                        "sender": alice,
                        "content": {"topic": "set when leaving"},
                    },
                    {
                        "type": EventTypes.Member,
                        "state_key": alice,
                        "room_id": room_id,
                        "sender": alice,
                        "content": {"membership": "leave"},
                    },
                ],
                ratelimit=False,
            )
        )

        # Incremental sync. A newly left room is sent down in the archived section.
        sync_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                alice_requester,
                generate_sync_config(alice, use_state_after=True),
                request_key=generate_request_key(),
                since_token=initial_sync_result.next_batch,
            )
        )

        # The room must appear in the archived section, with the topic change and
        # the leave in the timeline.
        self.assertEqual(len(sync_result.archived), 1)
        sync_room_result = sync_result.archived[0]
        self.assertEqual(sync_room_result.room_id, room_id)
        timeline_events = [event.event for event in sync_room_result.timeline.events]
        self.assertEqual(
            [(event.type, event.state_key) for event in timeline_events],
            [(EventTypes.Topic, ""), (EventTypes.Member, alice)],
        )
        topic_event, leave_event = (event.event_id for event in timeline_events)

        # state_after must have both the topic change and Alice's leave.
        self.assertEqual(
            {key: event.event_id for key, event in sync_room_result.state.items()},
            {
                (EventTypes.Topic, ""): topic_event,
                (EventTypes.Member, alice): leave_event,
            },
        )

    def _patch_get_latest_events(self, latest_events: list[str]) -> ContextManager:
        """Monkey-patch `get_prev_events_for_room`

        Returns a context manager which will replace the implementation of
        `get_prev_events_for_room` with one which returns `latest_events`.
        """
        return patch.object(
            self.hs.get_datastores().main,
            "get_prev_events_for_room",
            new_callable=AsyncMock,
            return_value=latest_events,
        )

    def test_call_invite_in_public_room_not_returned(self) -> None:
        user = self.register_user("alice", "password")
        tok = self.login(user, "password")
        room_id = self.helper.create_room_as(user, is_public=True, tok=tok)
        self.handler = self.hs.get_federation_handler()
        federation_event_handler = self.hs.get_federation_event_handler()

        async def _check_event_auth(
            origin: str | None, event: EventBase, context: EventContext
        ) -> None:
            pass

        federation_event_handler._check_event_auth = _check_event_auth  # type: ignore[method-assign]
        self.client = self.hs.get_federation_client()

        async def _check_sigs_and_hash_for_pulled_events_and_fetch(
            dest: str, pdus: Collection[EventBase], room_version: RoomVersion
        ) -> list[EventBase]:
            return list(pdus)

        self.client._check_sigs_and_hash_for_pulled_events_and_fetch = (  # type: ignore[method-assign]
            _check_sigs_and_hash_for_pulled_events_and_fetch  # type: ignore[assignment]
        )

        prev_events = self.get_success(self.store.get_prev_events_for_room(room_id))

        # create a call invite event
        call_event = make_test_pdu_event(
            {
                "type": EventTypes.CallInvite,
                "content": {},
                "room_id": room_id,
                "sender": user,
                "depth": 32,
                "prev_events": prev_events,
                "auth_events": prev_events,
                "origin_server_ts": self.clock.time_msec(),
            },
            RoomVersions.V10,
        )

        self.assertEqual(
            self.get_success(
                federation_event_handler.on_receive_pdu("test.serv", call_event)
            ),
            None,
        )

        # check that it is in DB
        recent_event = self.get_success(self.store.get_prev_events_for_room(room_id))
        self.assertIn(call_event.event_id, recent_event)

        # but that it does not come down /sync in public room
        sync_result: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(user),
                generate_sync_config(user, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        event_ids = []
        for event in sync_result.joined[0].timeline.events:
            event_ids.append(event.event.event_id)
        self.assertNotIn(call_event.event_id, event_ids)

        # it will come down in a private room, though
        user2 = self.register_user("bob", "password")
        tok2 = self.login(user2, "password")
        private_room_id = self.helper.create_room_as(
            user2, is_public=False, tok=tok2, extra_content={"preset": "private_chat"}
        )

        priv_prev_events = self.get_success(
            self.store.get_prev_events_for_room(private_room_id)
        )
        private_call_event = make_test_pdu_event(
            {
                "type": EventTypes.CallInvite,
                "content": {},
                "room_id": private_room_id,
                "sender": user,
                "depth": 32,
                "prev_events": priv_prev_events,
                "auth_events": priv_prev_events,
                "origin_server_ts": self.clock.time_msec(),
            },
            RoomVersions.V10,
        )

        self.assertEqual(
            self.get_success(
                federation_event_handler.on_receive_pdu("test.serv", private_call_event)
            ),
            None,
        )

        recent_events = self.get_success(
            self.store.get_prev_events_for_room(private_room_id)
        )
        self.assertIn(private_call_event.event_id, recent_events)

        private_sync_result: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(user2),
                generate_sync_config(user2, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )
        priv_event_ids = []
        for event in private_sync_result.joined[0].timeline.events:
            priv_event_ids.append(event.event.event_id)

        self.assertIn(private_call_event.event_id, priv_event_ids)

    def test_push_rules_with_bad_account_data(self) -> None:
        """Some old accounts have managed to set a `m.push_rules` account data,
        which we should ignore in /sync response.
        """

        user = self.register_user("alice", "password")

        # Insert the bad account data.
        self.get_success(
            self.store.add_account_data_for_user(user, AccountDataTypes.PUSH_RULES, {})
        )

        sync_result: SyncResult = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(user),
                generate_sync_config(user, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
            )
        )

        for account_dict in sync_result.account_data:
            if account_dict["type"] == AccountDataTypes.PUSH_RULES:
                # We should have lots of push rules here, rather than the bad
                # empty data.
                self.assertNotEqual(account_dict["content"], {})
                return

        self.fail("No push rules found")

    def test_wait_for_future_sync_token(self) -> None:
        """Test that if we receive a token that is ahead of our current token,
        we'll wait until the stream position advances.

        This can happen if replication streams start lagging, and the client's
        previous sync request was serviced by a worker ahead of ours.
        """
        user = self.register_user("alice", "password")

        # We simulate a lagging stream by getting a stream ID from the ID gen
        # and then waiting to mark it as "persisted".
        presence_id_gen = self.store.get_presence_stream_id_gen()
        ctx_mgr = presence_id_gen.get_next()
        stream_id = self.get_success(ctx_mgr.__aenter__())

        # Create the new token based on the stream ID above.
        current_token = self.hs.get_event_sources().get_current_token()
        since_token = current_token.copy_and_advance(StreamKeyType.PRESENCE, stream_id)

        sync_d = defer.ensureDeferred(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(user),
                generate_sync_config(user, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
                since_token=since_token,
                timeout=0,
            )
        )

        # This should block waiting for the presence stream to update
        #
        # Advance time a little bit to make the
        # `wait_for_stream_token(...)` sleep loop iterate.
        self.reactor.advance(Duration(seconds=2).as_secs())
        # It should still not be done yet
        self.assertFalse(sync_d.called)

        # Marking the stream ID as persisted should unblock the request.
        self.get_success(ctx_mgr.__aexit__(None, None, None))

        # Advance time to make another iteration of `wait_for_stream_token(...)` sleep
        # loop so it sees that we're finally caught up now.
        self.reactor.advance(Duration(seconds=1).as_secs())

        # Done waiting
        self.get_success(sync_d)

    @parameterized.expand(
        [(key,) for key in StreamKeyType.__members__.values()],
        name_func=lambda func, _, param: f"{func.__name__}_{param.args[0].name}",
    )
    def test_wait_for_invalid_future_sync_token(
        self, stream_key: StreamKeyType
    ) -> None:
        """Like the previous test, except we give a token that has a stream
        position ahead of what is in the DB, i.e. its invalid and we shouldn't
        wait for the stream to advance (as it may never do so).

        This can happen due to older versions of Synapse giving out stream
        positions without persisting them in the DB, and so on restart the
        stream would get reset back to an older position.
        """
        user = self.register_user("alice", "password")

        # Create a token and advance one of the streams.
        current_token = self.hs.get_event_sources().get_current_token()
        token_value = current_token.get_field(stream_key)

        # How we advance the streams depends on the type.
        if isinstance(token_value, int):
            since_token = current_token.copy_and_advance(stream_key, token_value + 1)
        elif isinstance(token_value, MultiWriterStreamToken):
            since_token = current_token.copy_and_advance(
                stream_key, MultiWriterStreamToken(stream=token_value.stream + 1)
            )
        elif isinstance(token_value, RoomStreamToken):
            since_token = current_token.copy_and_advance(
                stream_key, RoomStreamToken(stream=token_value.stream + 1)
            )
        else:
            raise Exception("Unreachable")

        sync_d = defer.ensureDeferred(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(user),
                generate_sync_config(user, use_state_after=self.use_state_after),
                request_key=generate_request_key(),
                since_token=since_token,
                timeout=0,
            )
        )

        # We should return without waiting for the presence stream to advance.
        self.get_success(sync_d)


def generate_sync_config(
    user_id: str,
    device_id: str | None = "device_id",
    filter_collection: FilterCollection | None = None,
    use_state_after: bool = False,
) -> SyncConfig:
    """Generate a sync config (with a unique request key).

    Args:
        user_id: user who is syncing.
        device_id: device that is syncing. Defaults to "device_id".
        filter_collection: filter to apply. Defaults to the default filter (ie,
            return everything, with a default limit)
        use_state_after: whether the `use_state_after` flag was set.
    """
    if filter_collection is None:
        filter_collection = Filtering(Mock()).DEFAULT_FILTER_COLLECTION

    return SyncConfig(
        user=UserID.from_string(user_id),
        filter_collection=filter_collection,
        is_guest=False,
        device_id=device_id,
        use_state_after=use_state_after,
    )


class SyncProfileUpdatesTestCase(tests.unittest.HomeserverTestCase):
    """Tests Sync Handler for profile updates."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.sync_handler = self.hs.get_sync_handler()
        self.profile_handler = self.hs.get_profile_handler()
        self.store = self.hs.get_datastores().main
        self.user = self.register_user("user", "password")
        self.tok = self.login("user", "password")
        self.other_user = self.register_user("other_user", "password")
        self.other_tok = self.login("other_user", "password")
        self.joined_room = self.helper.create_room_as(self.user, tok=self.tok)
        self.get_success(
            self.store.set_profile_field(
                UserID.from_string(self.user),
                ProfileFields.AVATAR_URL,
                "mxc://example.invalid/abcdef",
            )
        )
        self.get_success(
            self.store.set_profile_field(
                user_id=UserID.from_string(self.user),
                field_name="m.status",
                new_value={"text": "Swimming in the Great Lakes!", "emoji": "🏊"},
            )
        )
        self.helper.join(
            room=self.joined_room, user=self.other_user, tok=self.other_tok
        )

    def test_initial_sync_no_profile_updates_if_not_enabled(self) -> None:
        """Test that without `include_profile_updates_in_sync` enabled the initial sync
        response does not contain any profile updates."""
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )

        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    self.user,
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertEqual(initial_result.profile_updates, {})

    @override_config({"include_profile_updates_in_sync": True})
    def test_initial_sync_no_profile_updates_if_not_filtered_for(self) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the initial sync
        response does not contain any profile updates, if fields are not filtered for."""
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )

        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertEqual(
            initial_result.profile_updates,
            {},
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_initial_sync_responds_with_tracked_profile_updates(self) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the initial sync
        response does contain profile updates for users who share rooms, for the fields
        the client requests. This response should include our syncing user."""
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )
        # Also set a field the client doesn't want
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="displayname",
                new_value="New displayname",
            )
        )

        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {"ids": ["m.status"]}
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        assert initial_result.profile_updates[self.user] is not None
        assert initial_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            initial_result.profile_updates["@other_user:test"]["m.status"],
            {"text": "On holiday", "emoji": "🏖"},
        )
        self.assertFalse(
            "displayname" in initial_result.profile_updates["@other_user:test"].keys(),
        )
        self.assertCountEqual(
            initial_result.profile_updates.keys(),
            [
                self.user,
                "@other_user:test",
            ],
        )

    @parameterized.expand(
        [
            True,
            False,
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_initial_sync_does_not_include_untracked_users_profile_updates(
        self, is_lazy: bool
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the initial sync
        response does not contain profile updates for users who do not share rooms."""
        third_user = self.register_user("third_user", "password")
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(third_user),
                requester=create_requester(third_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )

        requester = create_requester(self.user)
        filter_json: dict[str, dict] = {
            "org.matrix.msc4429.profile_fields": {
                "ids": ["m.status", "displayname", "avatar_url"]
            }
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertIsNone(initial_result.profile_updates.get(third_user))

    @override_config({"include_profile_updates_in_sync": True})
    def test_initial_sync_lazy_loading_responds_with_only_profiles_with_events(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the initial sync
        lazy loading response does contain profile updates for events in the timeline.

        This test ensures lazy loading sync only returns profiles that we also have
        events for in the sync response. The second room in this test has the most
        recent events from "third_user" and thus we don't get the profile of
        "other_user" down the line, who is in the the same rooms as the syncer,
        but not in the second room.
        """
        third_user = self.register_user("third_user", "password")
        third_tok = self.login("third_user", "password")
        self.helper.join(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )

        requester = create_requester(self.user)

        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )
        # Check that lazy-loading filters out profile updates as well on initial sync.
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(third_user),
                requester=create_requester(third_user),
                field_name="m.status",
                new_value={"text": "On fire", "emoji": "🔥"},
            )
        )
        self.helper.send_messages(
            room_id=self.joined_room, num_events=1, tok=self.other_tok
        )
        self.helper.send_messages(
            room_id=self.joined_room, num_events=10, tok=third_tok
        )
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            },
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Only third_user is returned, as lazy loading filters out the events from
        # the other users
        self.assertCountEqual(
            initial_result.profile_updates.keys(),
            [
                "@third_user:test",
            ],
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_sends_down_profile_update_diffs(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync response does contain profile update diffs."""
        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )
        # Set a field the client didn't ask for
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="uninterestingfield",
                new_value="Content",
            )
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["m.status"],
            {"text": "On holiday", "emoji": "🏖"},
        )
        # We only send diffs in incremental sync for profile field updates
        self.assertFalse(
            "displayname"
            in incremental_result.profile_updates["@other_user:test"].keys(),
        )
        # The client didn't ask for this field
        self.assertFalse(
            "uninterestingfield"
            in incremental_result.profile_updates["@other_user:test"].keys(),
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_does_not_filter_profile_updates_when_lazy_loading(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync lazy loading response does contain profile updates even if the user would
        be filtered out by lazy loading.
        """
        third_user = self.register_user("third_user", "password")
        third_tok = self.login("third_user", "password")
        self.helper.join(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )

        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(third_user),
                requester=create_requester(third_user),
                field_name="m.status",
                new_value={"text": "On fire", "emoji": "🔥"},
            )
        )
        self.helper.send_messages(
            room_id=self.joined_room, num_events=1, tok=self.other_tok
        )
        self.helper.send_messages(
            room_id=self.joined_room, num_events=10, tok=third_tok
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(third_user),
                requester=create_requester(third_user),
                field_name="uninterestingfield",
                new_value="Content",
            )
        )
        # Join a federated user to the room
        self.get_success(
            inject_member_event(
                self.hs,
                self.joined_room,
                "@federateduser:federatedhs",
                "join",
            )
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname"]
                            },
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )

        # Ensure our federated user is filtered out, even though they have an
        # event in the joined room timeline
        self.assertFalse(
            "@federateduser:federatedhs" in incremental_result.profile_updates.keys()
        )

        # Lazy loading only filters initial sync profile updates. Incremental syncs
        # should include all tracked profile updates for the syncing user.
        self.assertCountEqual(
            incremental_result.profile_updates.keys(),
            [
                "@other_user:test",
                "@third_user:test",
            ],
        )
        assert incremental_result.profile_updates["@other_user:test"] is not None

        # This is a field update, so should be here
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["m.status"],
            {"text": "On holiday", "emoji": "🏖"},
        )

        # We don't have events for this user in this response, so their full profile
        # is not included
        self.assertFalse(
            "displayname"
            in incremental_result.profile_updates["@other_user:test"].keys(),
        )
        assert incremental_result.profile_updates["@third_user:test"] is not None

        # This user has events in the timeline, thus the fields the client asked for
        # are included
        self.assertEqual(
            incremental_result.profile_updates["@third_user:test"]["m.status"],
            {"text": "On fire", "emoji": "🔥"},
        )
        self.assertFalse(
            "uninterestingfield"
            in incremental_result.profile_updates["@third_user:test"].keys(),
        )
        self.assertEqual(
            incremental_result.profile_updates["@third_user:test"]["displayname"],
            "third_user",
        )

    @parameterized.expand(
        [
            [True, True],
            [False, False],
            [True, False],
            [False, True],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_sync_filters_out_profile_updates_from_federated_users(
        self,
        is_initial: bool,
        is_lazy: bool,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled any sync response
        doesn't contain federated users even if there are timeline events from them.
        """
        # Join a federated user to the room, causing a membership event into
        # the joined rooms sync response
        self.get_success(
            inject_member_event(
                self.hs,
                self.joined_room,
                "@federateduser1:federatedhs",
                "join",
            )
        )
        requester = create_requester(self.user)
        filter_json: dict[str, dict] = {
            "org.matrix.msc4429.profile_fields": {
                "ids": ["m.status", "displayname", "avatar_url"]
            },
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Ensure our federated user is filtered out, even though they have an
        # event in the joined room timeline
        self.assertFalse(
            "@federateduser1:federatedhs" in initial_result.profile_updates.keys()
        )
        if not is_initial:
            # Join another federated user to the room, causing a membership event into
            # the joined rooms sync response
            self.get_success(
                inject_member_event(
                    self.hs,
                    self.joined_room,
                    "@federateduser2:federatedhs",
                    "join",
                )
            )
            incremental_result = self.get_success(
                self.sync_handler.wait_for_sync_for_user(
                    requester,
                    since_token=initial_result.next_batch,
                    sync_config=generate_sync_config(
                        user_id=self.user,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json=filter_json,
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )

            # Ensure our federated user is filtered out, even though they have an
            # event in the joined room timeline
            self.assertFalse(
                "@federateduser2:federatedhs"
                in incremental_result.profile_updates.keys()
            )

    @parameterized.expand(
        [
            [True, True],
            [False, False],
            [True, False],
            [False, True],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_sync_response_always_includes_the_user_themselves(
        self,
        is_initial: bool,
        is_lazy: bool,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled any sync response
        always contains the users own updates.

        This test is made with a user that is not in any rooms, to prove our code
        to collect interested users from the profile updates always collect the user.
        """
        third_user = self.register_user("third_user", "password")
        requester = create_requester(third_user)
        filter_json: dict[str, dict] = {
            "org.matrix.msc4429.profile_fields": {"ids": ["field"]},
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }
        if is_initial:
            self.get_success(
                self.profile_handler.set_field(
                    target_user=UserID.from_string(third_user),
                    requester=create_requester(third_user),
                    field_name="field",
                    new_value="Content",
                )
            )
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=third_user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        if is_initial:
            assert initial_result.profile_updates["@third_user:test"] is not None
            self.assertEqual(
                initial_result.profile_updates["@third_user:test"]["field"],
                "Content",
            )
        else:
            self.get_success(
                self.profile_handler.set_field(
                    target_user=UserID.from_string(third_user),
                    requester=create_requester(third_user),
                    field_name="field",
                    new_value="Content",
                )
            )
            incremental_result = self.get_success(
                self.sync_handler.wait_for_sync_for_user(
                    requester,
                    since_token=initial_result.next_batch,
                    sync_config=generate_sync_config(
                        user_id=third_user,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json=filter_json,
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )
            assert incremental_result.profile_updates["@third_user:test"] is not None
            self.assertEqual(
                incremental_result.profile_updates["@third_user:test"]["field"],
                "Content",
            )

    @parameterized.expand(
        [
            [True, True],
            [False, False],
            [True, False],
            [False, True],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_sync_profile_updates_works_correctly_with_falsey_values(
        self,
        is_initial: bool,
        is_lazy: bool,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled a sync response
        correctly includes falsey profile field values.
        """
        requester = create_requester(self.user)
        filter_json: dict[str, dict] = {
            "org.matrix.msc4429.profile_fields": {"ids": ["falseyvaluefield"]},
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }
        for value in [False, 0, "", [], {}, None]:
            if is_initial:
                self.get_success(
                    self.profile_handler.set_field(
                        target_user=UserID.from_string(self.other_user),
                        requester=create_requester(self.other_user),
                        field_name="falseyvaluefield",
                        new_value=cast(JsonValue | dict[str, JsonValue], value),
                    )
                )
            initial_result = self.get_success(
                self.sync_handler.wait_for_sync_for_user(
                    requester,
                    sync_config=generate_sync_config(
                        user_id=self.user,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json=filter_json,
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )
            if is_initial:
                assert initial_result.profile_updates["@other_user:test"] is not None
                self.assertEqual(
                    initial_result.profile_updates["@other_user:test"][
                        "falseyvaluefield"
                    ],
                    value,
                )
            else:
                self.get_success(
                    self.profile_handler.set_field(
                        target_user=UserID.from_string(self.other_user),
                        requester=create_requester(self.other_user),
                        field_name="falseyvaluefield",
                        new_value=cast(JsonValue | dict[str, JsonValue], value),
                    )
                )
                incremental_result = self.get_success(
                    self.sync_handler.wait_for_sync_for_user(
                        requester,
                        since_token=initial_result.next_batch,
                        sync_config=generate_sync_config(
                            user_id=self.user,
                            filter_collection=FilterCollection(
                                hs=self.hs,
                                filter_json=filter_json,
                            ),
                        ),
                        request_key=generate_request_key(),
                    )
                )
                assert (
                    incremental_result.profile_updates["@other_user:test"] is not None
                )
                self.assertEqual(
                    incremental_result.profile_updates["@other_user:test"][
                        "falseyvaluefield"
                    ],
                    value,
                )

    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_lazy_loading_cache_filters_recently_sent_profiles_and_fields(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync lazy loading response filters out unchanged profiles or fields we have
        recently sent to the client.
        """
        requester = create_requester(self.user)
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="sooninterestingfield",
                new_value="Content",
            )
        )
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.helper.send_messages(
            room_id=self.joined_room,
            num_events=1,
            tok=self.other_tok,
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            },
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Lazy loading incremental sync should include profiles from events
        self.assertCountEqual(
            incremental_result.profile_updates.keys(),
            [
                "@other_user:test",
            ],
        )
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"],
            {
                "displayname": "other_user",
                # avatar_url unset (user doesn't have one)
            },
        )

        # If we have more events from the other_user, and do another lazy sync,
        # we don't expect the full profile to be sent again due to our cache.
        self.helper.send_messages(
            room_id=self.joined_room, num_events=1, tok=self.other_tok
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=incremental_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            },
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertCountEqual(
            incremental_result.profile_updates.keys(),
            [],
        )
        # However, if we again add an event, we do expect any fields the client didn't
        # previously ask for to be there.
        self.helper.send_messages(
            room_id=self.joined_room, num_events=1, tok=self.other_tok
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=incremental_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": [
                                    "m.status",
                                    "displayname",
                                    "avatar_url",
                                    "sooninterestingfield",
                                ]
                            },
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertCountEqual(
            incremental_result.profile_updates.keys(),
            [
                "@other_user:test",
            ],
        )
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            set(incremental_result.profile_updates["@other_user:test"].keys()),
            {"sooninterestingfield"},
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_sends_down_null_profile_if_user_no_longer_sharing_rooms(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync response includes a 'null' for users who are no longer sharing rooms, due
        to the other user leaving the last room.
        """
        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.helper.leave(
            room=self.joined_room, user=self.other_user, tok=self.other_tok
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertIsNone(
            incremental_result.profile_updates["@other_user:test"],
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_sends_down_null_profile_we_no_longer_sharing_rooms(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync response includes a 'null' for users who are no longer sharing rooms, due
        us leaving the last shared room.
        """
        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.helper.leave(
            room=self.joined_room,
            user=self.user,
            tok=self.tok,
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["m.status", "displayname", "avatar_url"]
                            }
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertIsNone(
            incremental_result.profile_updates["@other_user:test"],
        )

    @parameterized.expand(
        [
            True,
            False,
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_sends_down_deleted_fields(self, is_lazy: bool) -> None:
        """
        Tests that, with `include_profile_updates_in_sync` enabled,
        an incremental sync returns deleted fields as a `null` value, both for
        `displayname` (stored as its own column) and for
        generic custom fields (stored as JSON).
        """
        # Set up a user with `displayname` and `m.status` profile fields
        requester = create_requester(self.user)
        other_requester = create_requester(self.other_user)
        other_user = UserID.from_string(self.other_user)
        filter_json: dict = {
            "org.matrix.msc4429.profile_fields": {"ids": ["displayname", "m.status"]},
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }
        sync_config = generate_sync_config(
            user_id=self.user,
            filter_collection=FilterCollection(
                hs=self.hs,
                filter_json=filter_json,
            ),
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=other_user,
                requester=other_requester,
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Bob",
            )
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=other_user,
                requester=other_requester,
                field_name="m.status",
                new_value={"text": "On holiday"},
            )
        )

        # Do an initial sync after the point of those fields being set
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=sync_config,
                request_key=generate_request_key(),
            )
        )
        self.assertEqual(
            initial_result.profile_updates["@other_user:test"],
            {"displayname": "Bob", "m.status": {"text": "On holiday"}},
        )

        # Delete the displayname and the `m.status` profile fields
        self.get_success(
            self.profile_handler.set_field(
                target_user=other_user,
                requester=other_requester,
                field_name=ProfileFields.DISPLAYNAME,
                new_value="",
            )
        )
        self.get_success(
            self.profile_handler.delete_profile_field(
                target_user=other_user,
                requester=other_requester,
                field_name="m.status",
            )
        )

        # Do an incremental sync.
        # Expect the deletion of both fields to be communicated in it.
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=sync_config,
                request_key=generate_request_key(),
            )
        )
        self.assertEqual(
            incremental_result.profile_updates,
            # We currently represent deleted fields as `null`, even though
            # it's ambiguous (TODO MSC change)
            {"@other_user:test": {"displayname": None, "m.status": None}},
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_sends_down_all_requested_fields_for_users_who_have_joined(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync response includes all the requested fields of a user who has joined a room
        with the syncing user.
        """
        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["displayname", "avatar_url"]
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["displayname", "avatar_url"]
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )

        third_user = self.register_user("third_user", "password")
        third_tok = self.login("third_user", "password")
        self.helper.join(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )
        # Set a status field we don't expect to see in sync
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(third_user),
                requester=create_requester(third_user),
                field_name="m.status",
                new_value={"text": "On fire", "emoji": "🔥"},
            )
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=incremental_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {
                                "ids": ["displayname", "avatar_url"]
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        assert incremental_result.profile_updates["@third_user:test"] is not None
        self.assertCountEqual(
            incremental_result.profile_updates.keys(),
            [third_user],
        )
        self.assertEqual(
            incremental_result.profile_updates["@third_user:test"],
            {
                "displayname": "third_user",
                # avatar_url unset (user doesn't have one)
                # m.status unset (not requested in sync)
            },
        )

    @parameterized.expand(
        [
            True,
            False,
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_includes_own_profile_updates(self, is_lazy: bool) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync response includes ones own profile updates."""
        requester = create_requester(self.user)
        filter_json: dict[str, dict] = {
            "org.matrix.msc4429.profile_fields": {"ids": ["m.status", "avatar_url"]}
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Sanity-check that initial sync includes the fields
        self.assertEqual(
            initial_result.profile_updates["@user:test"],
            {
                "m.status": {"text": "Swimming in the Great Lakes!", "emoji": "🏊"},
                "avatar_url": "mxc://example.invalid/abcdef",
            },
        )
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.user),
                requester=requester,
                field_name="m.status",
                new_value={"text": "On holiday", "emoji": "🏖"},
            )
        )
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        assert incremental_result.profile_updates["@user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@user:test"],
            {
                "m.status": {"text": "On holiday", "emoji": "🏖"},
                # avatar_url not included (it didn't change during this sync window)
                # displayname not included (we didn't request it in sync)
            },
        )

    @parameterized.expand([[True, False], [True, True], [False, False], [False, True]])
    @override_config({"include_profile_updates_in_sync": True})
    def test_incremental_sync_join_leave_join_leave_includes_user_joining_and_leaving(
        self,
        eager_sync: bool,
        is_lazy: bool,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        sync response correctly handles multiple join / leave / join / leave in a row.

        In the first variant we sync and check after each iteration of join/leave.
        In the second variant we only sync at the end of all the join/leaves.
        We do both of these as lazy and not-lazy variants.

        This test checks that for a syncing user that is joining and leaving, a member
        of the room gets the right profile information down the line.
        """
        # Use third_user for this test as other_user is already joined
        third_user = self.register_user("third_user", "password")
        third_tok = self.login("third_user", "password")

        filter_json: dict[str, dict] = {
            "org.matrix.msc4429.profile_fields": {"ids": ["displayname", "avatar_url"]}
        }
        if is_lazy:
            filter_json["room"] = {
                "state": {
                    "lazy_load_members": True,
                },
            }

        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Join the room
        self.helper.join(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )
        next_token = initial_result.next_batch
        if eager_sync:
            incremental_result = self.get_success(
                self.sync_handler.wait_for_sync_for_user(
                    requester,
                    since_token=next_token,
                    sync_config=generate_sync_config(
                        user_id=self.user,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json=filter_json,
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )
            # We expect there to be the users profile
            self.assertIsNotNone(
                incremental_result.profile_updates["@third_user:test"],
            )
            next_token = incremental_result.next_batch
        # Leave the room
        self.helper.leave(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )
        if eager_sync:
            # Ensure we don't get caught by the cache
            self.reactor.advance((LAZY_LOADED_PROFILE_FIELDS_CACHE_MAX_AGE / 1000) + 1)
            incremental_result = self.get_success(
                self.sync_handler.wait_for_sync_for_user(
                    requester,
                    since_token=next_token,
                    sync_config=generate_sync_config(
                        user_id=self.user,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json=filter_json,
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )
            # We expect there to be a null profile
            self.assertIsNone(
                incremental_result.profile_updates["@third_user:test"],
            )
            next_token = incremental_result.next_batch
        # Join the room
        self.helper.join(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )
        if eager_sync:
            # Ensure we don't get caught by the cache
            self.reactor.advance((LAZY_LOADED_PROFILE_FIELDS_CACHE_MAX_AGE / 1000) + 1)
            incremental_result = self.get_success(
                self.sync_handler.wait_for_sync_for_user(
                    requester,
                    since_token=next_token,
                    sync_config=generate_sync_config(
                        user_id=self.user,
                        filter_collection=FilterCollection(
                            hs=self.hs,
                            filter_json=filter_json,
                        ),
                    ),
                    request_key=generate_request_key(),
                )
            )
            # We expect there to be the users profile
            self.assertIsNotNone(
                incremental_result.profile_updates["@third_user:test"],
            )
            next_token = incremental_result.next_batch
        # Leave the room
        self.helper.leave(
            room=self.joined_room,
            user=third_user,
            tok=third_tok,
        )
        # Ensure we don't get caught by the cache
        self.reactor.advance((LAZY_LOADED_PROFILE_FIELDS_CACHE_MAX_AGE / 1000) + 1)
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=next_token,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # The end result should be null profile
        self.assertIsNone(
            incremental_result.profile_updates["@third_user:test"],
        )

    @parameterized.expand(
        [
            ["string value", "new string value"],
            [True, False],
            [None, "not None"],
            [[], ["with item"]],
            [{}, {"key": "value"}],
            [{"foo": "bar"}, {"bar": "foo"}],
            [42, 42.24],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_profile_updates_dont_get_silenced_by_cache(
        self,
        value: str | bool | list | dict | int | float | None,
        new_value: str | bool | list | dict | int | float | None,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        lazy sync response includes all the profile update changes for the user, even
        if the profile field has been recently sent and is in our lazy loading cache.

        Parameterize across different types of potential value types that profile
        field updates could have to ensure robustness.
        """
        requester = create_requester(self.user)
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {"ids": ["field"]},
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertFalse(
            "@other_user:test" in initial_result.profile_updates,
        )

        # Update the field
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="field",
                new_value=cast(JsonValue | dict[str, JsonValue], value),
            )
        )
        # Also send an event
        self.helper.send(self.joined_room, "Foo", tok=self.other_tok)
        # Sync
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {"ids": ["field"]},
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # We should have the field change in our sync response.
        # It will also be added to the lazy loading cache, so the same field value
        # isn't sent again immediately.
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["field"],
            value,
        )

        # Update the field again, busting our cache
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="field",
                new_value=cast(JsonValue | dict[str, JsonValue], new_value),
            )
        )
        # Also send an event
        self.helper.send(self.joined_room, "Foo", tok=self.other_tok)
        # Sync
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=incremental_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json={
                            "org.matrix.msc4429.profile_fields": {"ids": ["field"]},
                            "room": {
                                "state": {
                                    "lazy_load_members": True,
                                },
                            },
                        },
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Even though the field was added to the lazy loading members cache,
        # it should come through as an update, as the field value changed.
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["field"],
            new_value,
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_lazy_loading_cache_and_multiple_updates_to_the_same_field(
        self,
    ) -> None:
        """Test that with `include_profile_updates_in_sync` enabled the incremental
        lazy sync response includes an update to a field, even when the value changes
        back to a value set and cached previously.
        """
        requester = create_requester(self.user)
        filter_json = {
            "org.matrix.msc4429.profile_fields": {"ids": ["field"]},
            "room": {
                "state": {
                    "lazy_load_members": True,
                },
            },
        }
        initial_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        self.assertFalse(
            "@other_user:test" in initial_result.profile_updates,
        )

        # Update the field
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="field",
                new_value="value",
            )
        )
        # Also send an event
        self.helper.send(self.joined_room, "Foo", tok=self.other_tok)
        # Sync
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=initial_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # We should have the field change in our sync response.
        # It will also be added to the lazy loading cache, so the same field value
        # isn't sent again immediately.
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["field"],
            "value",
        )

        # Update the field again, busting our cache
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="field",
                new_value="new value",
            )
        )
        # Also send an event
        self.helper.send(self.joined_room, "Foo", tok=self.other_tok)
        # Sync
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=incremental_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Even though the field was added to the lazy loading members cache,
        # it should come through as an update, as the field value changed.
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["field"],
            "new value",
        )

        # Update the field again, but to the previous value
        self.get_success(
            self.profile_handler.set_field(
                target_user=UserID.from_string(self.other_user),
                requester=create_requester(self.other_user),
                field_name="field",
                new_value="value",
            )
        )
        # Also send an event
        self.helper.send(self.joined_room, "Foo", tok=self.other_tok)
        # Sync
        incremental_result = self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                requester,
                since_token=incremental_result.next_batch,
                sync_config=generate_sync_config(
                    user_id=self.user,
                    filter_collection=FilterCollection(
                        hs=self.hs,
                        filter_json=filter_json,
                    ),
                ),
                request_key=generate_request_key(),
            )
        )
        # Even though we've quite recently sent down this value, we should still
        # see it again as it is a change
        assert incremental_result.profile_updates["@other_user:test"] is not None
        self.assertEqual(
            incremental_result.profile_updates["@other_user:test"]["field"],
            "value",
        )


class SyncStateAfterTestCase(tests.unittest.HomeserverTestCase):
    """Tests Sync Handler state behavior when using `use_state_after."""

    servlets = [
        admin.register_servlets,
        knock.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.sync_handler = self.hs.get_sync_handler()
        self.store = self.hs.get_datastores().main

        # AuthBlocking reads from the hs' config on initialization. We need to
        # modify its config instead of the hs'
        self.auth_blocking = self.hs.get_auth_blocking()

    def test_initial_sync_multiple_deltas(self) -> None:
        """Test that if multiple state deltas have happened during processing of
        a full state sync we return the correct state"""

        user = self.register_user("user", "password")
        tok = self.login("user", "password")

        # Create a room as the user and set some custom state.
        joined_room = self.helper.create_room_as(user, tok=tok)

        first_state = self.helper.send_state(
            joined_room, event_type="m.test_event", body={"num": 1}, tok=tok
        )

        # Take a snapshot of the stream token, to simulate doing an initial sync
        # at this point.
        end_stream_token = self.hs.get_event_sources().get_current_token()

        # Send some state *after* the stream token
        self.helper.send_state(
            joined_room, event_type="m.test_event", body={"num": 2}, tok=tok
        )

        # Calculating the full state will return the first state, and not the
        # second.
        state = self.get_success(
            self.sync_handler._compute_state_delta_for_full_sync(
                room_id=joined_room,
                sync_config=generate_sync_config(user, use_state_after=True),
                batch=TimelineBatch(
                    prev_batch=end_stream_token, events=[], limited=True
                ),
                end_token=end_stream_token,
                members_to_fetch=None,
                timeline_state={},
                joined=True,
            )
        )
        self.assertEqual(state[("m.test_event", "")], first_state["event_id"])

    def test_incremental_sync_multiple_deltas(self) -> None:
        """Test that if multiple state deltas have happened since an incremental
        state sync we return the correct state"""

        user = self.register_user("user", "password")
        tok = self.login("user", "password")

        # Create a room as the user and set some custom state.
        joined_room = self.helper.create_room_as(user, tok=tok)

        # Take a snapshot of the stream token, to simulate doing an incremental sync
        # from this point.
        since_token = self.hs.get_event_sources().get_current_token()

        self.helper.send_state(
            joined_room, event_type="m.test_event", body={"num": 1}, tok=tok
        )

        # Send some state *after* the stream token
        second_state = self.helper.send_state(
            joined_room, event_type="m.test_event", body={"num": 2}, tok=tok
        )

        end_stream_token = self.hs.get_event_sources().get_current_token()

        # Calculating the incrementals state will return the second state, and not the
        # first.
        state, _ = self.get_success(
            self.sync_handler._compute_state_delta_for_incremental_sync(
                room_id=joined_room,
                sync_config=generate_sync_config(user, use_state_after=True),
                batch=TimelineBatch(
                    prev_batch=end_stream_token, events=[], limited=True
                ),
                since_token=since_token,
                end_token=end_stream_token,
                members_to_fetch=None,
                timeline_state={},
                joined=True,
            )
        )
        self.assertEqual(state[("m.test_event", "")], second_state["event_id"])

    def test_incremental_sync_lazy_loaded_no_timeline(self) -> None:
        """Test that lazy-loading with an empty timeline doesn't return the full
        state.

        There was a bug where an empty state filter would cause the DB to return
        the full state, rather than an empty set.
        """
        user = self.register_user("user", "password")
        tok = self.login("user", "password")

        # Create a room as the user and set some custom state.
        joined_room = self.helper.create_room_as(user, tok=tok)

        since_token = self.hs.get_event_sources().get_current_token()
        end_stream_token = self.hs.get_event_sources().get_current_token()

        state, _ = self.get_success(
            self.sync_handler._compute_state_delta_for_incremental_sync(
                room_id=joined_room,
                sync_config=generate_sync_config(user, use_state_after=True),
                batch=TimelineBatch(
                    prev_batch=end_stream_token, events=[], limited=True
                ),
                since_token=since_token,
                end_token=end_stream_token,
                members_to_fetch=set(),
                timeline_state={},
                joined=True,
            )
        )

        self.assertEqual(state, {})


class SyncOutOfBandMembershipTestCase(tests.unittest.FederatingHomeserverTestCase):
    """Tests the Sync Handler with memberships in rooms the server is not in."""

    servlets = [
        admin.register_servlets,
        knock.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.sync_handler = self.hs.get_sync_handler()
        self.inviter = "@inviter:" + self.OTHER_SERVER_NAME
        self.room_version = RoomVersions.V10

    def _receive_invite(self, room_id: str, user_id: str) -> str:
        """Receive an invite for `user_id` from `self.inviter` over federation.

        Returns:
            The ID of the invite event.
        """
        invite_pdu: JsonDict = {
            "room_id": room_id,
            "depth": 1,
            "auth_events": [],
            "prev_events": [],
            "origin_server_ts": 1,
            "sender": self.inviter,
            "type": EventTypes.Member,
            "state_key": user_id,
            "content": {"membership": Membership.INVITE},
        }
        self.add_hashes_and_signatures_from_other_server(invite_pdu, self.room_version)
        invite_event_id = make_event_from_dict(invite_pdu, self.room_version).event_id
        self.get_success(
            self.hs.get_federation_server().on_invite_request(
                origin=self.OTHER_SERVER_NAME,
                expected_room_id=room_id,
                expected_event_id=invite_event_id,
                event_json=invite_pdu,
                room_version_id=self.room_version.identifier,
            )
        )
        return invite_event_id

    def _receive_rescission(
        self, room_id: str, user_id: str, invite_event_id: str
    ) -> EventBase:
        """Receive a leave over federation from `self.inviter` rescinding the invite.

        Returns:
            The rescinding leave event.
        """
        leave_pdu: JsonDict = {
            "room_id": room_id,
            "depth": 2,
            "auth_events": [invite_event_id],
            "prev_events": [invite_event_id],
            "origin_server_ts": 2,
            "sender": self.inviter,
            "type": EventTypes.Member,
            "state_key": user_id,
            "content": {"membership": Membership.LEAVE},
        }
        self.add_hashes_and_signatures_from_other_server(leave_pdu, self.room_version)
        leave_event = make_event_from_dict(leave_pdu, self.room_version)
        self.get_success(
            self.hs.get_federation_event_handler().on_receive_pdu(
                self.OTHER_SERVER_NAME, leave_event
            )
        )
        return leave_event

    def _sync(
        self,
        user_id: str,
        filter_dict: JsonDict,
        since_token: StreamToken | None = None,
        use_state_after: bool = False,
    ) -> SyncResult:
        return self.get_success(
            self.sync_handler.wait_for_sync_for_user(
                create_requester(user_id),
                generate_sync_config(
                    user_id,
                    filter_collection=FilterCollection(self.hs, filter_dict),
                    use_state_after=use_state_after,
                ),
                request_key=generate_request_key(),
                since_token=since_token,
            )
        )

    @parameterized.expand(
        [
            ("initial_sync", True, {"include_leave": True}, False),
            ("initial_sync_without_include_leave", True, {}, False),
            (
                "initial_sync_lazy_load_members",
                True,
                {"include_leave": True, "state": {"lazy_load_members": True}},
                False,
            ),
            ("initial_sync_state_after", True, {"include_leave": True}, True),
            ("incremental_sync", False, {"include_leave": True}, False),
            ("incremental_sync_without_include_leave", False, {}, False),
        ]
    )
    def test_rescinded_invite(
        self,
        _: str,
        initial_sync: bool,
        room_filter: JsonDict,
        use_state_after: bool,
    ) -> None:
        """A remote invite rescinded by the inviter is returned as an archived room
        with the rescinding leave in its timeline, with or without `include_leave`,
        like any other room the user was kicked from."""
        user = self.register_user("user", "password")
        room_id = "!room:" + self.OTHER_SERVER_NAME

        invite_event_id = self._receive_invite(room_id, user)
        since_token = self._sync(user, {}).next_batch
        leave_event = self._receive_rescission(room_id, user, invite_event_id)

        sync_result = self._sync(
            user,
            {"room": room_filter},
            since_token=None if initial_sync else since_token,
            use_state_after=use_state_after,
        )

        self.assertEqual([r.room_id for r in sync_result.archived], [room_id])
        self.assertEqual(
            [e.event.event_id for e in sync_result.archived[0].timeline.events],
            [leave_event.event_id],
        )

    def test_rejected_invite_initial_sync(self) -> None:
        """A remote invite the user rejected is returned as an archived room with
        the rejection in its timeline on an initial sync with `include_leave`."""
        user = self.register_user("user", "password")
        room_id = "!room:" + self.OTHER_SERVER_NAME

        invite_event_id = self._receive_invite(room_id, user)
        # Make rejecting the invite through the inviting server fail, so the server
        # rejects it locally as an out of band leave.
        with patch.object(
            self.hs.get_federation_handler(),
            "do_remotely_reject_invite",
            side_effect=Exception(),
        ):
            reject_event_id, _ = self.get_success(
                self.hs.get_room_member_handler().remote_reject_invite(
                    invite_event_id,
                    txn_id=None,
                    requester=create_requester(user),
                    content={},
                )
            )

        sync_result = self._sync(user, {"room": {"include_leave": True}})

        self.assertEqual([r.room_id for r in sync_result.archived], [room_id])
        self.assertEqual(
            [e.event.event_id for e in sync_result.archived[0].timeline.events],
            [reject_event_id],
        )

    def test_de_outliered_rescission_initial_sync(self) -> None:
        """A rescinding leave that is later persisted with state, so it is no
        longer an outlier, is returned once in an initial sync's timeline."""
        user = self.register_user("user", "password")
        room_id = "!room:" + self.OTHER_SERVER_NAME

        invite_event_id = self._receive_invite(room_id, user)
        leave_event = self._receive_rescission(room_id, user, invite_event_id)

        state_group = self.get_success(
            self.hs.get_datastores().state.store_state_group(
                leave_event.event_id,
                room_id,
                prev_group=None,
                delta_ids=None,
                current_state_ids={(EventTypes.Member, user): leave_event.event_id},
            )
        )
        de_outliered = make_event_from_dict(
            leave_event.get_pdu_json(), self.room_version
        )
        persistence = self.hs.get_storage_controllers().persistence
        assert persistence is not None
        self.get_success(
            persistence.persist_event(
                de_outliered,
                EventContext.with_state(
                    self.hs.get_storage_controllers(),
                    state_group=state_group,
                    state_group_before_event=state_group,
                    state_delta_due_to_event={},
                    partial_state=False,
                    state_group_deltas={},
                ),
            )
        )
        stored = self.get_success(
            self.hs.get_datastores().main.get_event(leave_event.event_id)
        )
        self.assertFalse(stored.internal_metadata.is_outlier())
        self.assertTrue(stored.internal_metadata.is_out_of_band_membership())

        sync_result = self._sync(user, {"room": {"include_leave": True}})

        self.assertEqual([r.room_id for r in sync_result.archived], [room_id])
        self.assertEqual(
            [e.event.event_id for e in sync_result.archived[0].timeline.events],
            [leave_event.event_id],
        )

    def test_initial_sync_only_passes_out_of_band_leaves(self) -> None:
        """`_load_filtered_recents` relies on an initial sync passing no
        `potential_recents` other than an out of band membership. Check every kind of
        room membership an initial sync handles."""
        user = self.register_user("user", "password")
        tok = self.login("user", "password")
        other = self.register_user("other", "password")
        other_tok = self.login("other", "password")

        # Joined.
        self.helper.create_room_as(user, tok=tok)

        # Left.
        left_room = self.helper.create_room_as(user, tok=tok)
        self.helper.leave(left_room, user, tok=tok)

        # Kicked.
        kicked_room = self.helper.create_room_as(other, tok=other_tok)
        self.helper.join(kicked_room, user, tok=tok)
        self.helper.change_membership(
            kicked_room,
            src=other,
            targ=user,
            membership=Membership.LEAVE,
            tok=other_tok,
        )

        # Banned.
        banned_room = self.helper.create_room_as(other, tok=other_tok)
        self.helper.join(banned_room, user, tok=tok)
        self.helper.ban(banned_room, src=other, targ=user, tok=other_tok)

        # Invited. Not a room entry, so never reaches `_load_filtered_recents`.
        # Included so that this test fails if it becomes one that passes events.
        invite_room = self.helper.create_room_as(other, tok=other_tok)
        self.helper.invite(invite_room, src=other, targ=user, tok=other_tok)

        # Knocked. Not a room entry, so never reaches `_load_filtered_recents`.
        # Included so that this test fails if it becomes one that passes events.
        knock_room = self.helper.create_room_as(
            other, room_version=self.room_version.identifier, tok=other_tok
        )
        self.helper.send_state(
            knock_room,
            EventTypes.JoinRules,
            {"join_rule": JoinRules.KNOCK},
            tok=other_tok,
        )
        channel = self.make_request(
            "POST", f"/_matrix/client/v3/knock/{knock_room}", {}, tok
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.result)

        # Out of band leave.
        remote_room_id = "!room:" + self.OTHER_SERVER_NAME
        invite_event_id = self._receive_invite(remote_room_id, user)
        self._receive_rescission(remote_room_id, user, invite_event_id)

        with patch.object(
            self.sync_handler,
            "_load_filtered_recents",
            AsyncMock(wraps=self.sync_handler._load_filtered_recents),
        ) as load_filtered_recents:
            self._sync(user, {"room": {"include_leave": True}})

        passed_recents = [
            call.kwargs["potential_recents"]
            for call in load_filtered_recents.call_args_list
        ]
        for potential_recents in passed_recents:
            if potential_recents is not None:
                # The only events an initial sync may pass are a single out of band
                # leave, which `_load_filtered_recents` sends after the history.
                self.assertEqual(len(potential_recents), 1)
                self.assertTrue(
                    potential_recents[0].internal_metadata.is_out_of_band_membership()
                )
        # The out of band leave was passed, so the check above is not vacuous.
        self.assertEqual(
            len([r for r in passed_recents if r is not None]), 1, passed_recents
        )

    @parameterized.expand(
        [
            ("limit_1", 1, False),
            ("limit_3", 3, False),
            ("limit_3_with_gap", 3, True),
        ]
    )
    def test_rescinded_invite_after_leaving_initial_sync(
        self, _: str, timeline_limit: int, with_gap: bool
    ) -> None:
        """When the user was previously in the room, an initial sync returns the
        history they can see followed by the rescinding leave, and the state at
        the start of that timeline. This holds when the room's history has a gap."""
        user = self.register_user("user", "password")
        tok = self.login("user", "password")

        room_id = self.helper.create_room_as(
            user, room_version=self.room_version.identifier, tok=tok
        )
        name_event_id = self.helper.send_state(
            room_id, EventTypes.Name, {"name": "the room"}, tok=tok
        )["event_id"]
        message_event_id = self.helper.send(room_id, "message", tok=tok)["event_id"]
        if with_gap:
            store = self.hs.get_datastores().main
            message_position = self.get_success(
                store.get_position_for_event(message_event_id)
            )
            self.get_success(
                store.db_pool.simple_insert(
                    "timeline_gaps",
                    {
                        "room_id": room_id,
                        "instance_name": message_position.instance_name,
                        "stream_ordering": message_position.stream,
                    },
                )
            )
        own_leave_event_id = self.helper.leave(room_id, user, tok=tok)["event_id"]

        invite_event_id = self._receive_invite(room_id, user)
        leave_event = self._receive_rescission(room_id, user, invite_event_id)

        sync_result = self._sync(
            user,
            {"room": {"include_leave": True, "timeline": {"limit": timeline_limit}}},
        )

        self.assertEqual([r.room_id for r in sync_result.archived], [room_id])
        room_result = sync_result.archived[0]
        # Sync keeps the most recent `timeline_limit` events.
        expected_timeline = [message_event_id, own_leave_event_id, leave_event.event_id]
        self.assertEqual(
            [e.event.event_id for e in room_result.timeline.events],
            expected_timeline[-timeline_limit:],
        )
        # The room's earlier history, such as its creation, doesn't fit.
        self.assertTrue(room_result.timeline.limited)
        self.assertEqual(
            room_result.state[(EventTypes.Name, "")].event_id, name_event_id
        )


class LazyLoadedMembersCacheTestCase(tests.unittest.TestCase):
    """Direct tests of the per-device cache of lazy-loaded members sent."""

    # A position after every other position in these tests.
    _END = RoomStreamToken(stream=1000)

    @staticmethod
    def _token(stream: int) -> StreamToken:
        """A token whose room position is `stream`. Only the room position
        matters to the cache."""
        return StreamToken.START.copy_and_replace(
            StreamKeyType.ROOM, RoomStreamToken(stream=stream)
        )

    def _respond(
        self,
        cache: LazyLoadedMembersCache,
        since: int | None,
        ends_at: int,
        sent: Sequence[str] = (),
    ) -> None:
        """Build a response from `since` that ends at `ends_at` and sends the
        membership `$<name>` of each `@<name>:test` in `sent`."""
        since_token = None if since is None else self._token(since)
        with cache.building_response(since_token) as handle:
            handle.next_batch = RoomStreamToken(stream=ends_at)
            for name in sent:
                handle.mark_sent(f"@{name}:test", f"${name}")

    def _cached(self, cache: LazyLoadedMembersCache, name: str) -> bool:
        """Whether the cache holds the membership `$<name>` of `@<name>:test`,
        at any position."""
        return cache.was_sent(f"@{name}:test", f"${name}", self._END)

    def test_forgets_only_entries_after_since(self) -> None:
        """A request from `since` forgets the entries recorded after it and
        keeps the rest."""
        cache = LazyLoadedMembersCache()
        cache.record("@a:test", "$a", RoomStreamToken(stream=5))
        cache.record("@b:test", "$b", RoomStreamToken(stream=7))

        # The client synced past both responses.
        self._respond(cache, since=7, ends_at=7)
        self.assertTrue(self._cached(cache, "a"))
        self.assertTrue(self._cached(cache, "b"))

        # The client lost the response that ended at 7.
        self._respond(cache, since=6, ends_at=7)
        self.assertTrue(self._cached(cache, "a"))
        self.assertFalse(self._cached(cache, "b"))

        # A later request from an even older token forgets the rest.
        self._respond(cache, since=4, ends_at=7)
        self.assertFalse(self._cached(cache, "a"))

    def test_only_entries_at_or_before_since_are_trusted(self) -> None:
        """A response does not trust an entry recorded after its `since`,
        including one recorded while it is being built."""
        cache = LazyLoadedMembersCache()
        cache.record("@old:test", "$old", RoomStreamToken(stream=4))

        with cache.building_response(self._token(4)) as handle:
            # Another response for the device is built in the meantime.
            self._respond(cache, since=4, ends_at=5, sent=["a"])
            self.assertTrue(self._cached(cache, "a"))

            self.assertTrue(handle.was_sent("@old:test", "$old"))
            self.assertFalse(handle.was_sent("@a:test", "$a"))
            handle.next_batch = RoomStreamToken(stream=6)
            handle.mark_sent("@b:test", "$b")

        # Once built, it deleted the other response's entry, and recorded its
        # own as it ended later.
        self.assertFalse(self._cached(cache, "a"))
        self.assertTrue(self._cached(cache, "b"))
        self.assertTrue(self._cached(cache, "old"))

    def test_initial_sync_forgets_everything(self) -> None:
        """An initial sync has no `since`, so it trusts nothing and deletes
        everything. It still records only if it ends after the newest
        position. A client that processed the response ending there has not
        seen it."""
        cache = LazyLoadedMembersCache()
        cache.record("@a:test", "$a", RoomStreamToken(stream=5))
        with cache.building_response(None) as handle:
            self.assertFalse(handle.was_sent("@a:test", "$a"))
            handle.next_batch = RoomStreamToken(stream=5)
            handle.mark_sent("@b:test", "$b")
        self.assertFalse(self._cached(cache, "a"))
        self.assertFalse(self._cached(cache, "b"))

        self._respond(cache, since=None, ends_at=6, sent=["c"])
        self.assertTrue(self._cached(cache, "c"))

    def test_different_event_is_not_sent(self) -> None:
        """An entry only covers the membership event it was recorded with, so
        a changed membership counts as not sent."""
        cache = LazyLoadedMembersCache()
        cache.record("@a:test", "$a1", RoomStreamToken(stream=5))
        self.assertFalse(cache.was_sent("@a:test", "$a2", self._END))

    def test_out_of_order_records_are_still_forgotten(self) -> None:
        """Entries need not be recorded in position order. Those after a
        request's `since` must still be forgotten."""
        cache = LazyLoadedMembersCache()
        cache.record("@b:test", "$b", RoomStreamToken(stream=7))
        cache.record("@a:test", "$a", RoomStreamToken(stream=5))

        self._respond(cache, since=6, ends_at=7)
        self.assertTrue(self._cached(cache, "a"))
        self.assertFalse(self._cached(cache, "b"))

    def test_evicts_least_recently_used(self) -> None:
        """The cache holds `LAZY_LOADED_MEMBERS_CACHE_MAX_SIZE` entries and
        evicts the least recently used one. A hit counts as a use."""
        cache = LazyLoadedMembersCache()
        for i in range(LAZY_LOADED_MEMBERS_CACHE_MAX_SIZE):
            cache.record(f"@u{i}:test", f"$u{i}", RoomStreamToken(stream=1))
        # Touch the oldest entry so that it is no longer the eviction candidate.
        self.assertTrue(self._cached(cache, "u0"))

        cache.record("@new:test", "$new", RoomStreamToken(stream=1))
        self.assertTrue(self._cached(cache, "u0"))
        self.assertFalse(self._cached(cache, "u1"))
        self.assertTrue(self._cached(cache, "new"))

    def test_response_ending_at_newest_position_records_nothing(self) -> None:
        """A response from before the newest entry forgets the newer entries.
        If it ends at the same position as the response that carried them,
        it records nothing. The client that processed that response has not
        seen this one. A response that ends later records."""
        cache = LazyLoadedMembersCache()
        cache.record("@a:test", "$a", RoomStreamToken(stream=5))

        self._respond(cache, since=4, ends_at=5, sent=["b"])
        self.assertFalse(self._cached(cache, "a"))
        self.assertFalse(self._cached(cache, "b"))

        self._respond(cache, since=4, ends_at=6, sent=["c"])
        self.assertTrue(self._cached(cache, "c"))

    def test_forgetting_keeps_the_newest_position(self) -> None:
        """Forgetting entries must not forget the position they were recorded
        at. A later response from the same `since` finds nothing left to
        forget, and must still record nothing if it ends at that position."""
        cache = LazyLoadedMembersCache()
        cache.record("@a:test", "$a", RoomStreamToken(stream=5))

        self._respond(cache, since=4, ends_at=5)
        self.assertFalse(self._cached(cache, "a"))

        self._respond(cache, since=4, ends_at=5, sent=["b"])
        self.assertFalse(self._cached(cache, "b"))

    def test_newest_position_survives_eviction(self) -> None:
        """The newest position is kept even when the entries recorded at it
        have been evicted, as a response can send more members than the
        cache holds."""
        cache = LazyLoadedMembersCache()
        cache.record("@old:test", "$old", RoomStreamToken(stream=5))
        for i in range(LAZY_LOADED_MEMBERS_CACHE_MAX_SIZE):
            cache.record(f"@u{i}:test", f"$u{i}", RoomStreamToken(stream=5))
        self.assertFalse(self._cached(cache, "old"))

        self._respond(cache, since=4, ends_at=5, sent=["b"])
        self.assertFalse(self._cached(cache, "b"))

    def test_response_sending_no_members_raises_newest(self) -> None:
        """A response that sent no members still raises the newest position.
        Otherwise a response built at the same time and ending at the same
        position would record, and the client that processed the first would
        trust what only the second sent."""
        cache = LazyLoadedMembersCache()
        with cache.building_response(self._token(3)) as handle:
            self._respond(cache, since=3, ends_at=5)

            handle.next_batch = RoomStreamToken(stream=5)
            handle.mark_sent("@a:test", "$a")
        self.assertFalse(self._cached(cache, "a"))

    def test_response_ending_where_a_client_is_records_nothing(self) -> None:
        """A request from `since` says a client is at `since`, even if no
        response built on this cache ended there because the cache is new or
        the response was built elsewhere. A response built at the same time
        that ends at `since` must not record, as that client has not seen
        it."""
        cache = LazyLoadedMembersCache()
        with cache.building_response(self._token(100)) as handle:
            self._respond(cache, since=50, ends_at=100, sent=["a"])
            self.assertFalse(self._cached(cache, "a"))
            self.assertFalse(handle.was_sent("@a:test", "$a"))
            handle.next_batch = RoomStreamToken(stream=101)
            handle.mark_sent("@b:test", "$b")
        self.assertTrue(self._cached(cache, "b"))

    def test_dropped_response_ending_later_is_forgotten(self) -> None:
        """Two responses are built at the same time. The client processes the
        one that ends first, and the other records as it ends later. The
        client's next request does not trust what the other sent, and
        deletes it."""
        cache = LazyLoadedMembersCache()
        with cache.building_response(self._token(3)) as dropped:
            self._respond(cache, since=3, ends_at=5, sent=["a"])
            dropped.next_batch = RoomStreamToken(stream=6)
            dropped.mark_sent("@b:test", "$b")
        self.assertTrue(self._cached(cache, "b"))

        with cache.building_response(self._token(5)) as handle:
            self.assertFalse(handle.was_sent("@b:test", "$b"))
            handle.next_batch = RoomStreamToken(stream=7)
        self.assertFalse(self._cached(cache, "b"))

    def test_failed_response_records_nothing(self) -> None:
        """A response that was not built never reached the client, so it
        neither records nor raises the newest position."""
        cache = LazyLoadedMembersCache()
        with self.assertRaises(RuntimeError):
            with cache.building_response(None) as handle:
                handle.next_batch = RoomStreamToken(stream=5)
                handle.mark_sent("@a:test", "$a")
                # Conditional only so that mypy does not see the rest of the
                # block as unreachable.
                if handle.since is None:
                    raise RuntimeError("cancelled")
        self.assertFalse(self._cached(cache, "a"))

        self._respond(cache, since=None, ends_at=5, sent=["b"])
        self.assertTrue(self._cached(cache, "b"))
