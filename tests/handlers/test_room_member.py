from unittest.mock import AsyncMock, patch

from parameterized import parameterized

from twisted.internet.testing import MemoryReactor

import synapse.rest.admin
import synapse.rest.client.login
import synapse.rest.client.register
import synapse.rest.client.room
from synapse.api.constants import AccountDataTypes, EventTypes, Membership
from synapse.api.errors import AuthError, Codes, LimitExceededError, SynapseError
from synapse.api.room_versions import RoomVersions
from synapse.crypto.event_signing import add_hashes_and_signatures
from synapse.events import EventBase
from synapse.federation.federation_client import SendJoinResult
from synapse.server import HomeServer
from synapse.types import JsonDict, UserID, create_requester
from synapse.util.clock import Clock

from tests.replication._base import BaseMultiWorkerStreamTestCase
from tests.server import make_request
from tests.test_utils.event_builders import make_test_pdu_event
from tests.unittest import (
    FederatingHomeserverTestCase,
    HomeserverTestCase,
    override_config,
)


class TestJoinsLimitedByPerRoomRateLimiter(FederatingHomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        synapse.rest.client.login.register_servlets,
        synapse.rest.client.room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_room_member_handler()

        # Create three users.
        self.alice = self.register_user("alice", "pass")
        self.alice_token = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_token = self.login("bob", "pass")
        self.chris = self.register_user("chris", "pass")
        self.chris_token = self.login("chris", "pass")

        # Create a room on this homeserver. Note that this counts as a join: it
        # contributes to the rate limiter's count of actions
        self.room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.room_version = self.hs.config.server.default_room_version

    @override_config({"rc_joins_per_room": {"per_second": 0.1, "burst_count": 2}})
    def test_local_user_local_joins_contribute_to_limit_and_are_limited(self) -> None:
        # The rate limiter has accumulated one token from Alice's join after the create
        # event.
        # Try joining the room as Bob.
        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.bob),
                target=UserID.from_string(self.bob),
                room_id=self.room_id,
                action=Membership.JOIN,
            )
        )

        # The rate limiter bucket is full. A second join should be denied.
        self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.chris),
                target=UserID.from_string(self.chris),
                room_id=self.room_id,
                action=Membership.JOIN,
            ),
            LimitExceededError,
        )

    @override_config({"rc_joins_per_room": {"per_second": 0.1, "burst_count": 2}})
    def test_local_user_profile_edits_dont_contribute_to_limit(self) -> None:
        # The rate limiter has accumulated one token from Alice's join after the create
        # event. Alice should still be able to change her displayname.
        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.alice),
                room_id=self.room_id,
                action=Membership.JOIN,
                content={"displayname": "Alice Cooper"},
            )
        )

        # Still room in the limiter bucket. Chris's join should be accepted.
        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.chris),
                target=UserID.from_string(self.chris),
                room_id=self.room_id,
                action=Membership.JOIN,
            )
        )

    @override_config({"rc_joins_per_room": {"per_second": 0.1, "burst_count": 1}})
    def test_remote_joins_contribute_to_rate_limit(self) -> None:
        # Join once, to fill the rate limiter bucket.
        #
        # To do this we have to mock the responses from the remote homeserver.
        # We also patch out a bunch of event checks on our end. All we're really
        # trying to check here is that remote joins will bump the rate limter when
        # they are persisted.
        create_event_source: JsonDict = {
            "auth_events": [],
            "content": {
                "room_version": self.room_version.identifier,
            },
            "depth": 1,
            "origin_server_ts": 0,
            "prev_events": [],
            "sender": f"@creator:{self.OTHER_SERVER_NAME}",
            "state_key": "",
            "type": EventTypes.Create,
        }

        self.add_hashes_and_signatures_from_other_server(create_event_source)
        create_event = make_test_pdu_event(
            create_event_source,
            self.room_version,
        )

        # Extract the room_id for use below
        initially_unjoined_room_id = create_event.room_id

        join_event_source = {
            "auth_events": [],
            "content": {"membership": "join"},
            "depth": 2,
            "origin_server_ts": 100,
            "prev_events": [create_event.event_id],
            "sender": self.bob,
            "state_key": self.bob,
            "room_id": initially_unjoined_room_id,
            "type": EventTypes.Member,
        }
        add_hashes_and_signatures(
            self.room_version,
            join_event_source,
            self.hs.hostname,
            self.hs.signing_key,
        )
        join_event = make_test_pdu_event(
            join_event_source,
            self.room_version,
        )

        mock_make_membership_event = AsyncMock(
            return_value=(
                self.OTHER_SERVER_NAME,
                join_event,
                self.room_version,
            )
        )
        mock_send_join = AsyncMock(
            return_value=SendJoinResult(
                join_event,
                self.OTHER_SERVER_NAME,
                state=[create_event],
                auth_chain=[create_event],
                partial_state=False,
                servers_in_room=frozenset(),
                state_dag=None,
            )
        )

        with (
            patch.object(
                self.handler.federation_handler.federation_client,
                "make_membership_event",
                mock_make_membership_event,
            ),
            patch.object(
                self.handler.federation_handler.federation_client,
                "send_join",
                mock_send_join,
            ),
            patch(
                "synapse.event_auth._is_membership_change_allowed",
                return_value=None,
            ),
            patch(
                "synapse.handlers.federation_event.check_state_dependent_auth_rules",
                return_value=None,
            ),
        ):
            self.get_success(
                self.handler.update_membership(
                    requester=create_requester(self.bob),
                    target=UserID.from_string(self.bob),
                    room_id=initially_unjoined_room_id,
                    action=Membership.JOIN,
                    remote_room_hosts=[self.OTHER_SERVER_NAME],
                )
            )

            # Try to join as Chris. Should get denied.
            self.get_failure(
                self.handler.update_membership(
                    requester=create_requester(self.chris),
                    target=UserID.from_string(self.chris),
                    room_id=initially_unjoined_room_id,
                    action=Membership.JOIN,
                    remote_room_hosts=[self.OTHER_SERVER_NAME],
                ),
                LimitExceededError,
            )

    # TODO: test that remote joins to a room are rate limited.
    #   Could do this by setting the burst count to 1, then:
    #   - remote-joining a room
    #   - immediately leaving
    #   - trying to remote-join again.


class TestReplicatedJoinsLimitedByPerRoomRateLimiter(BaseMultiWorkerStreamTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        synapse.rest.client.login.register_servlets,
        synapse.rest.client.room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_room_member_handler()

        # Create three users.
        self.alice = self.register_user("alice", "pass")
        self.alice_token = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_token = self.login("bob", "pass")
        self.chris = self.register_user("chris", "pass")
        self.chris_token = self.login("chris", "pass")

        # Create a room on this homeserver.
        # Note that this counts as a
        self.room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)
        self.intially_unjoined_room_id = "!example:otherhs"

    @override_config({"rc_joins_per_room": {"per_second": 0.01, "burst_count": 2}})
    def test_local_users_joining_on_another_worker_contribute_to_rate_limit(
        self,
    ) -> None:
        # The rate limiter has accumulated one token from Alice's join after the create
        # event.
        self.replicate()

        # Spawn another worker and have bob join via it.
        worker_app = self.make_worker_hs(
            "synapse.app.generic_worker", extra_config={"worker_name": "other worker"}
        )
        worker_site = self._hs_to_site[worker_app]
        channel = make_request(
            self.reactor,
            worker_site,
            "POST",
            f"/_matrix/client/v3/rooms/{self.room_id}/join",
            access_token=self.bob_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # wait for join to arrive over replication
        self.replicate()

        # Try to join as Chris on the worker. Should get denied because Alice
        # and Bob have both joined the room.
        self.get_failure(
            worker_app.get_room_member_handler().update_membership(
                requester=create_requester(self.chris),
                target=UserID.from_string(self.chris),
                room_id=self.room_id,
                action=Membership.JOIN,
            ),
            LimitExceededError,
        )

        # Try to join as Chris on the original worker. Should get denied because Alice
        # and Bob have both joined the room.
        self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.chris),
                target=UserID.from_string(self.chris),
                room_id=self.room_id,
                action=Membership.JOIN,
            ),
            LimitExceededError,
        )


class RoomMemberMasterHandlerTestCase(HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        synapse.rest.client.login.register_servlets,
        synapse.rest.client.room.register_servlets,
        synapse.rest.client.register.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_room_member_handler()
        self.store = hs.get_datastores().main

        # Create two users.
        self.alice = self.register_user("alice", "pass")
        self.alice_ID = UserID.from_string(self.alice)
        self.alice_token = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_ID = UserID.from_string(self.bob)
        self.bob_token = self.login("bob", "pass")

        # Create a room on this homeserver.
        self.room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

    def test_leave_and_forget(self) -> None:
        """Tests that forget a room is successfully. The test is performed with two users,
        as forgetting by the last user respectively after all users had left the
        is a special edge case."""
        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)

        # alice is not the last room member that leaves and forgets the room
        self.helper.leave(self.room_id, user=self.alice, tok=self.alice_token)
        self.get_success(self.handler.forget(self.alice_ID, self.room_id))
        self.assertTrue(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

        # the server has not forgotten the room
        self.assertFalse(
            self.get_success(self.store.is_locally_forgotten_room(self.room_id))
        )

    def test_leave_and_unforget(self) -> None:
        """Tests if rejoining a room unforgets the room, so that it shows up in sync again."""
        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)

        # alice is not the last room member that leaves and forgets the room
        self.helper.leave(self.room_id, user=self.alice, tok=self.alice_token)
        self.get_success(self.handler.forget(self.alice_ID, self.room_id))
        self.assertTrue(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

        self.helper.join(self.room_id, user=self.alice, tok=self.alice_token)
        self.assertFalse(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

        # the server has not forgotten the room
        self.assertFalse(
            self.get_success(self.store.is_locally_forgotten_room(self.room_id))
        )

    @override_config({"forget_rooms_on_leave": True})
    def test_leave_and_auto_forget(self) -> None:
        """Tests the `forget_rooms_on_leave` config option."""
        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)

        # alice is not the last room member that leaves and forgets the room
        self.helper.leave(self.room_id, user=self.alice, tok=self.alice_token)
        self.assertTrue(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

    def test_leave_and_forget_last_user(self) -> None:
        """Tests that forget a room is successfully when the last user has left the room."""

        # alice is the last room member that leaves and forgets the room
        self.helper.leave(self.room_id, user=self.alice, tok=self.alice_token)
        self.get_success(self.handler.forget(self.alice_ID, self.room_id))
        self.assertTrue(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

        # the server has forgotten the room
        self.assertTrue(
            self.get_success(self.store.is_locally_forgotten_room(self.room_id))
        )

    def test_forget_when_not_left(self) -> None:
        """Tests that a user cannot forget a room that they are still in."""
        self.get_failure(self.handler.forget(self.alice_ID, self.room_id), SynapseError)

    def test_nonlocal_room_user_action(self) -> None:
        """
        Test that non-local user ids cannot perform room actions through
        this homeserver.
        """
        alien_user_id = UserID.from_string("@cheeky_monkey:matrix.org")
        bad_room_id = f"{self.room_id}+BAD_ID"

        exc = self.get_failure(
            self.handler.update_membership(
                create_requester(self.alice),
                alien_user_id,
                bad_room_id,
                "unban",
            ),
            SynapseError,
        ).value

        self.assertEqual(exc.errcode, Codes.BAD_JSON)

    def test_rejoin_forgotten_by_user(self) -> None:
        """Test that a user that has forgotten a room can do a re-join.
        The room was not forgotten from the local server.
        One local user is still member of the room."""
        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)

        self.helper.leave(self.room_id, user=self.alice, tok=self.alice_token)
        self.get_success(self.handler.forget(self.alice_ID, self.room_id))
        self.assertTrue(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

        # the server has not forgotten the room
        self.assertFalse(
            self.get_success(self.store.is_locally_forgotten_room(self.room_id))
        )

        self.helper.join(self.room_id, user=self.alice, tok=self.alice_token)
        # TODO: A join to a room does not invalidate the forgotten cache
        # see https://github.com/matrix-org/synapse/issues/13262
        self.store.did_forget.invalidate_all()
        self.assertFalse(
            self.get_success(self.store.did_forget(self.alice, self.room_id))
        )

    def test_deduplicate_joins(self) -> None:
        """
        Test that calling /join multiple times does not store a new state group.
        """

        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)

        sql = "SELECT COUNT(*) FROM state_groups WHERE room_id = ?"
        rows = self.get_success(
            self.store.db_pool.execute("test_deduplicate_joins", sql, self.room_id)
        )
        initial_count = rows[0][0]

        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)
        rows = self.get_success(
            self.store.db_pool.execute("test_deduplicate_joins", sql, self.room_id)
        )
        new_count = rows[0][0]

        self.assertEqual(initial_count, new_count)

    @override_config({"allow_guest_access": True})
    def test_repeat_join_as_guest_does_not_create_state_groups(self) -> None:
        room_id = self.helper.create_room_as(
            self.alice, is_public=True, tok=self.alice_token
        )
        self.helper.send_state(
            room_id,
            EventTypes.GuestAccess,
            {"guest_access": "can_join"},
            tok=self.alice_token,
        )
        channel = self.make_request(
            "POST", "/_matrix/client/v3/register?kind=guest", {}
        )
        self.assertEqual(channel.code, 200, channel.result)
        guest_token = channel.json_body["access_token"]
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/join",
            {},
            access_token=guest_token,
        )
        self.assertEqual(channel.code, 200, channel.result)
        store = self.hs.get_datastores().main
        before = self.get_success(
            store.db_pool.simple_select_one_onecol(
                "state_groups", {}, "count(*)", allow_none=False
            )
        )
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/join",
            {},
            access_token=guest_token,
        )
        self.assertEqual(channel.code, 200, channel.result)
        after = self.get_success(
            store.db_pool.simple_select_one_onecol(
                "state_groups", {}, "count(*)", allow_none=False
            )
        )
        self.assertEqual(after, before)

    def test_repeat_join_does_not_create_new_state_groups(self) -> None:
        """Repeated /join requests should not create new state groups.

        Unlike the membership endpoint, /join does not include the
        membership in the request content.
        """
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/join/{self.room_id}",
            {},
            access_token=self.bob_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        sql = "SELECT COUNT(*) FROM state_groups WHERE room_id = ?"
        rows = self.get_success(
            self.store.db_pool.execute(
                "test_repeat_join_does_not_create_new_state_groups",
                sql,
                self.room_id,
            )
        )
        initial_count = rows[0][0]

        for _ in range(3):
            channel = self.make_request(
                "POST",
                f"/_matrix/client/v3/join/{self.room_id}",
                {},
                access_token=self.bob_token,
            )
            self.assertEqual(channel.code, 200, channel.json_body)

        rows = self.get_success(
            self.store.db_pool.execute(
                "test_repeat_join_does_not_create_new_state_groups",
                sql,
                self.room_id,
            )
        )
        new_count = rows[0][0]

        self.assertEqual(initial_count, new_count)

    def test_kick_user_who_has_already_left(self) -> None:
        """Kicking a user who is no longer in the room is refused, even
        when the request is identical to the original kick.
        """
        self.helper.join(self.room_id, user=self.bob, tok=self.bob_token)

        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{self.room_id}/kick",
            {"user_id": self.bob, "reason": "testing"},
            access_token=self.alice_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{self.room_id}/kick",
            {"user_id": self.bob, "reason": "testing"},
            access_token=self.alice_token,
        )
        self.assertEqual(channel.code, 403, channel.json_body)

    def _receive_invite_from_remote_server(self) -> str:
        """
        Has a remote server invite bob to a room our server is not in.

        Returns:
            The room ID.
        """
        remote_server = "other.invalid"
        room_id = f"!room:{remote_server}"

        # The remote server invites bob. Our server stores the invite as an
        # outlier: it has no other event of the room.
        invite = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": Membership.INVITE},
                "room_id": room_id,
                "sender": f"@inviter:{remote_server}",
                "state_key": self.bob,
            },
            # Room IDs of later room versions are the hash of a create event, which
            # this test does not build.
            RoomVersions.V11,
        )
        self.get_success(
            self.hs.get_federation_handler().on_invite_request(
                origin=remote_server, event=invite, room_version=invite.room_version
            )
        )
        return room_id

    def _reject_invite_from_unreachable_server(self) -> tuple[str, str]:
        """
        Has bob reject an invite to a room our server is not in, sent by a server
        that cannot be reached.

        Returns:
            The room ID and the event ID of bob's leave.
        """
        room_id = self._receive_invite_from_remote_server()

        # Bob rejects the invite. The `make_leave` request to the remote server
        # fails, so our server builds the leave itself, as another outlier.
        with patch.object(
            self.hs.get_federation_client(),
            "make_membership_event",
            AsyncMock(side_effect=SynapseError(502, "Failed to make_leave")),
        ):
            leave_event_id, _ = self.get_success(
                self.handler.update_membership(
                    requester=create_requester(self.bob),
                    target=self.bob_ID,
                    room_id=room_id,
                    action=Membership.LEAVE,
                )
            )
        return room_id, leave_event_id

    def test_repeat_leave_after_out_of_band_leave(self) -> None:
        """
        Leaving a room again after an out-of-band leave returns the existing leave,
        and a leave with a different reason is forbidden.
        """
        # Bob's leave is an outlier in a room our server is not in, so there is no
        # event to build a second leave on.
        room_id, leave_event_id = self._reject_invite_from_unreachable_server()

        # Clients repeat the request when they did not see the first leave. The
        # same leave again returns the event we already have.
        event_id, _ = self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.bob),
                target=self.bob_ID,
                room_id=room_id,
                action=Membership.LEAVE,
            )
        )
        self.assertEqual(event_id, leave_event_id)

        # A different leave would be a new event. It is refused, as the auth rules
        # refuse a leave from a user who has already left.
        failure = self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.bob),
                target=self.bob_ID,
                room_id=room_id,
                action=Membership.LEAVE,
                content={"reason": "changed my mind"},
            ),
            AuthError,
        )
        self.assertEqual(failure.value.code, 403)

    @parameterized.expand([(Membership.INVITE,), (Membership.BAN,), ("kick",)])
    def test_membership_change_after_out_of_band_leave(self, action: str) -> None:
        """
        A local user cannot invite, ban or kick in a room our server is not in and
        has no forward extremities of.
        """
        # The only events our server has of the room are bob's invite and leave,
        # both outliers.
        room_id, _ = self._reject_invite_from_unreachable_server()

        # Alice is not in the room either, so the request is refused. There is no
        # event to build her invite, ban or kick on.
        failure = self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=self.bob_ID,
                room_id=room_id,
                action=action,
            ),
            AuthError,
        )
        self.assertEqual(failure.value.code, 403)

    def test_forget_pending_out_of_band_invite(self) -> None:
        """A user cannot forget a room they hold a pending remote invite to."""
        # Bob's invite is an outlier, absent from the room's current state.
        room_id = self._receive_invite_from_remote_server()

        failure = self.get_failure(
            self.handler.forget(self.bob_ID, room_id), SynapseError
        )
        self.assertEqual(failure.value.code, 400)
        self.assertFalse(self.get_success(self.store.did_forget(self.bob, room_id)))

    def test_forget_after_rejecting_out_of_band_invite(self) -> None:
        """A user can forget a room after rejecting its remote invite."""
        room_id, _ = self._reject_invite_from_unreachable_server()

        self.get_success(self.handler.forget(self.bob_ID, room_id))
        self.assertTrue(self.get_success(self.store.did_forget(self.bob, room_id)))


class TestMSC4155InviteFiltering(FederatingHomeserverTestCase):
    """Tests for MSC4155-style invite filtering."""

    servlets = [
        synapse.rest.admin.register_servlets,
        synapse.rest.client.login.register_servlets,
        synapse.rest.client.room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_room_member_handler()
        self.fed_handler = hs.get_federation_handler()
        self.store = hs.get_datastores().main

        # Create three users.
        self.alice = self.register_user("alice", "pass")
        self.alice_token = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_token = self.login("bob", "pass")

    @override_config({"experimental_features": {"msc4155_enabled": True}})
    def test_misc4155_block_invite_local(self) -> None:
        """Test that MSC4155 will block a user from being invited to a room"""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.MSC4155_INVITE_PERMISSION_CONFIG,
                {
                    "blocked_users": [self.alice],
                },
            )
        )

        f = self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.bob),
                room_id=room_id,
                action=Membership.INVITE,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, "M_INVITE_BLOCKED")

    @override_config({"experimental_features": {"msc4155_enabled": False}})
    def test_msc4155_disabled_allow_invite_local(self) -> None:
        """Test that MSC4155 will block a user from being invited to a room"""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.MSC4155_INVITE_PERMISSION_CONFIG,
                {
                    "blocked_users": [self.alice],
                },
            )
        )

        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.bob),
                room_id=room_id,
                action=Membership.INVITE,
            ),
        )

    @override_config({"experimental_features": {"msc4155_enabled": True}})
    def test_msc4155_block_invite_remote(self) -> None:
        """Test that MSC4155 will block a remote user from being invited to a room"""
        # A remote user who sends the invite
        remote_server = "otherserver"
        remote_user = "@otheruser:" + remote_server

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.MSC4155_INVITE_PERMISSION_CONFIG,
                {"blocked_users": [remote_user]},
            )
        )

        room_id = self.helper.create_room_as(
            room_creator=self.alice, tok=self.alice_token
        )
        room_version = self.get_success(self.store.get_room_version(room_id))

        invite_event = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": "invite"},
                "room_id": room_id,
                "sender": remote_user,
                "state_key": self.bob,
                "depth": 32,
                "prev_events": [],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )

        f = self.get_failure(
            self.fed_handler.on_invite_request(
                origin=remote_server,
                event=invite_event,
                room_version=invite_event.room_version,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, "M_INVITE_BLOCKED")

    @override_config({"experimental_features": {"msc4155_enabled": True}})
    def test_msc4155_block_invite_remote_server(self) -> None:
        """Test that MSC4155 will block a remote server's user from being invited to a room"""
        # A remote user who sends the invite
        remote_server = "otherserver"
        remote_user = "@otheruser:" + remote_server

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.MSC4155_INVITE_PERMISSION_CONFIG,
                {"blocked_servers": [remote_server]},
            )
        )

        room_id = self.helper.create_room_as(
            room_creator=self.alice, tok=self.alice_token
        )
        room_version = self.get_success(self.store.get_room_version(room_id))

        invite_event = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": "invite"},
                "room_id": room_id,
                "sender": remote_user,
                "state_key": self.bob,
                "depth": 32,
                "prev_events": [],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )

        f = self.get_failure(
            self.fed_handler.on_invite_request(
                origin=remote_server,
                event=invite_event,
                room_version=invite_event.room_version,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, "M_INVITE_BLOCKED")


class TestMSC4380InviteBlocking(FederatingHomeserverTestCase):
    """Tests for MSC4380-style invite filtering."""

    servlets = [
        synapse.rest.admin.register_servlets,
        synapse.rest.client.login.register_servlets,
        synapse.rest.client.room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_room_member_handler()
        self.fed_handler = hs.get_federation_handler()
        self.store = hs.get_datastores().main

        # Create two users.
        self.alice = self.register_user("alice", "pass")
        self.alice_token = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_token = self.login("bob", "pass")

    def test_misc4380_block_invite_local(self) -> None:
        """Test that MSC4380 will block a user from being invited to a room"""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.INVITE_PERMISSION_CONFIG,
                {
                    "default_action": "block",
                },
            )
        )

        f = self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.bob),
                room_id=room_id,
                action=Membership.INVITE,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, "M_INVITE_BLOCKED")

    def test_misc4380_non_string_setting(self) -> None:
        """Test that `default_action` being set to something non-stringy is the same as "accept"."""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.INVITE_PERMISSION_CONFIG,
                {
                    "default_action": 1,
                },
            )
        )

        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.bob),
                room_id=room_id,
                action=Membership.INVITE,
            )
        )

    @override_config({"experimental_features": {"msc4155_enabled": True}})
    def test_msc4380_empty_config_falls_back_to_msc4155(self) -> None:
        """Test that an empty MSC4380 config does not take precedence over an
        MSC4155 config."""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.INVITE_PERMISSION_CONFIG,
                {},
            )
        )
        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.MSC4155_INVITE_PERMISSION_CONFIG,
                {"blocked_users": [self.alice]},
            )
        )

        f = self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.bob),
                room_id=room_id,
                action=Membership.INVITE,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, "M_INVITE_BLOCKED")

    def test_msc4380_block_invite_remote(self) -> None:
        """Test that MSC4380 will block a user from being invited to a room by a remote user."""
        # A remote user who sends the invite
        remote_server = "otherserver"
        remote_user = "@otheruser:" + remote_server

        self.get_success(
            self.store.add_account_data_for_user(
                self.bob,
                AccountDataTypes.INVITE_PERMISSION_CONFIG,
                {"default_action": "block"},
            )
        )

        room_id = self.helper.create_room_as(
            room_creator=self.alice, tok=self.alice_token
        )
        room_version = self.get_success(self.store.get_room_version(room_id))

        invite_event = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": "invite"},
                "room_id": room_id,
                "sender": remote_user,
                "state_key": self.bob,
                "depth": 32,
                "prev_events": [],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )

        f = self.get_failure(
            self.fed_handler.on_invite_request(
                origin=remote_server,
                event=invite_event,
                room_version=invite_event.room_version,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, "M_INVITE_BLOCKED")


class TestInvitingDeactivatedUsers(FederatingHomeserverTestCase):
    """Tests that invites for deactivated local users are refused."""

    servlets = [
        synapse.rest.admin.register_servlets,
        synapse.rest.client.login.register_servlets,
        synapse.rest.client.room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_room_member_handler()
        self.fed_handler = hs.get_federation_handler()
        self.store = hs.get_datastores().main

        self.alice = self.register_user("alice", "pass")
        self.alice_token = self.login("alice", "pass")
        self.bob = self.register_user("bob", "pass")
        self.carol = self.register_user("carol", "pass")

        self.get_success(
            hs.get_deactivate_account_handler().deactivate_account(
                self.bob,
                erase_data=False,
                requester=create_requester(self.alice),
                by_admin=True,
            )
        )

    def test_block_invite_local(self) -> None:
        """A deactivated local user cannot be invited by a local user."""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        # Inviting a user whose account is still active keeps working.
        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.carol),
                room_id=room_id,
                action=Membership.INVITE,
            )
        )

        f = self.get_failure(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string(self.bob),
                room_id=room_id,
                action=Membership.INVITE,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, Codes.FORBIDDEN)

    def test_allow_invite_for_unknown_user(self) -> None:
        """Users which don't exist can still be invited, e.g. appservice ghosts."""
        room_id = self.helper.create_room_as(self.alice, tok=self.alice_token)

        self.get_success(
            self.handler.update_membership(
                requester=create_requester(self.alice),
                target=UserID.from_string("@ghost:test"),
                room_id=room_id,
                action=Membership.INVITE,
            )
        )

    def test_block_invite_remote(self) -> None:
        """A deactivated local user cannot be invited over federation either."""
        remote_server = "otherserver"
        remote_user = "@otheruser:" + remote_server

        room_id = self.helper.create_room_as(
            room_creator=self.alice, tok=self.alice_token
        )
        room_version = self.get_success(self.store.get_room_version(room_id))

        def make_invite(target: str) -> EventBase:
            return make_test_pdu_event(
                {
                    "type": EventTypes.Member,
                    "content": {"membership": "invite"},
                    "room_id": room_id,
                    "sender": remote_user,
                    "state_key": target,
                    "depth": 32,
                    "prev_events": [],
                    "auth_events": [],
                    "origin_server_ts": self.clock.time_msec(),
                },
                room_version,
            )

        # Inviting a user whose account is still active keeps working.
        active_invite = make_invite(self.carol)
        self.get_success(
            self.fed_handler.on_invite_request(
                origin=remote_server,
                event=active_invite,
                room_version=active_invite.room_version,
            )
        )

        deactivated_invite = make_invite(self.bob)
        f = self.get_failure(
            self.fed_handler.on_invite_request(
                origin=remote_server,
                event=deactivated_invite,
                room_version=deactivated_invite.room_version,
            ),
            SynapseError,
        ).value
        self.assertEqual(f.code, 403)
        self.assertEqual(f.errcode, Codes.FORBIDDEN)
