#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2019 The Matrix.org Foundation C.I.C.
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
import logging
from typing import Callable, Collection
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from parameterized import parameterized
from signedjson.key import generate_signing_key, get_verify_key
from signedjson.sign import sign_json
from unpaddedbase64 import encode_base64

from twisted.internet.defer import Deferred
from twisted.internet.testing import MemoryReactor

from synapse.api.constants import EventTypes, Membership
from synapse.api.errors import (
    AuthError,
    Codes,
    LimitExceededError,
    NotFoundError,
    SynapseError,
)
from synapse.api.room_versions import RoomVersions
from synapse.events import EventBase
from synapse.events.snapshot import EventContext
from synapse.federation.federation_client import SendJoinResult
from synapse.federation.transport.server import (
    Authenticator,
    register_servlets as register_federation_servlets,
)
from synapse.replication.http import ReplicationRestResource
from synapse.rest import admin
from synapse.rest.client import login, room
from synapse.server import HomeServer
from synapse.storage.databases.main.events_worker import EventCacheEntry
from synapse.types import JsonDict
from synapse.util.clock import Clock
from synapse.util.duration import Duration

from tests import unittest
from tests.federation._remote_join import RemoteJoinHelper
from tests.replication._base import BaseMultiWorkerStreamTestCase
from tests.test_utils.event_builders import make_test_event, make_test_pdu_event

logger = logging.getLogger(__name__)


class FederationTestCase(unittest.FederatingHomeserverTestCase):
    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        hs = self.setup_test_homeserver()
        self.handler = hs.get_federation_handler()
        self.store = hs.get_datastores().main
        return hs

    def test_exchange_revoked_invite(self) -> None:
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")

        room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)

        # Send a 3PID invite event with an empty body so it's considered as a revoked one.
        invite_token = "sometoken"
        self.helper.send_state(
            room_id=room_id,
            event_type=EventTypes.ThirdPartyInvite,
            state_key=invite_token,
            body={},
            tok=tok,
        )

        d = self.handler.on_exchange_third_party_invite_request(
            origin="example.org",
            room_id=room_id,
            event_dict={
                "type": EventTypes.Member,
                "room_id": room_id,
                "sender": user_id,
                "state_key": "@someone:example.org",
                "content": {
                    "membership": "invite",
                    "third_party_invite": {
                        "display_name": "alice",
                        "signed": {
                            "mxid": "@someone:example.org",
                            "token": invite_token,
                            "signatures": {
                                "magic.forest": {
                                    "ed25519:3": "fQpGIW1Snz+pwLZu6sTy2aHy/DYWWTspTJRPyNp0PKkymfIsNffysMl6ObMMFdIJhk6g6pwlIqZ54rxo8SLmAg"
                                }
                            },
                        },
                    },
                },
            },
        )

        failure = self.get_failure(d, AuthError).value

        self.assertEqual(failure.code, 403, failure)
        self.assertEqual(failure.errcode, Codes.FORBIDDEN, failure)
        self.assertEqual(failure.msg, "You are not invited to this room.")

    @parameterized.expand(
        [
            ("ban", lambda body: body["content"].update(membership="ban")),
            ("leave", lambda body: body["content"].update(membership="leave")),
            ("not_a_member_event", lambda body: body.update(type="m.room.custom")),
            (
                "no_third_party_invite",
                lambda body: body["content"].pop("third_party_invite"),
            ),
            (
                "mxid_does_not_match_state_key",
                lambda body: body["content"]["third_party_invite"]["signed"].update(
                    mxid="@someone_else:example.org"
                ),
            ),
            ("other_room", lambda body: body.update(room_id="!other:test")),
            (
                "invitee_not_on_origin_server",
                lambda body: (
                    body.update(state_key="@someone:other.example"),
                    body["content"]["third_party_invite"]["signed"].update(
                        mxid="@someone:other.example"
                    ),
                ),
            ),
            ("missing_sender", lambda body: body.pop("sender")),
        ]
    )
    def test_exchange_rejects_anything_but_a_third_party_invite(
        self, _name: str, tamper: Callable[[JsonDict], object]
    ) -> None:
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")
        room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)

        event_dict: JsonDict = {
            "type": EventTypes.Member,
            "room_id": room_id,
            "sender": user_id,
            "state_key": "@someone:example.org",
            "content": {
                "membership": "invite",
                "third_party_invite": {
                    "display_name": "alice",
                    "signed": {
                        "mxid": "@someone:example.org",
                        "token": "sometoken",
                        "signatures": {"magic.forest": {"ed25519:3": "signature"}},
                    },
                },
            },
        }
        tamper(event_dict)

        d = self.handler.on_exchange_third_party_invite_request(
            origin="example.org", room_id=room_id, event_dict=event_dict
        )

        failure = self.get_failure(d, SynapseError).value
        self.assertEqual(failure.code, 400, failure)
        self.assertEqual(failure.errcode, Codes.INVALID_PARAM, failure)

    def test_exchange_rebuilds_event_from_validated_fields_only(self) -> None:
        """Extra untrusted fields in the request body must not be signed into
        the resulting m.room.member invite event.
        """
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")
        room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)

        signing_key = generate_signing_key("1")
        pub_key = encode_base64(get_verify_key(signing_key).encode())
        invite_token = "validtoken"
        invitee = "@someone:example.org"

        self.helper.send_state(
            room_id=room_id,
            event_type=EventTypes.ThirdPartyInvite,
            state_key=invite_token,
            body={
                "display_name": "alice@example.org",
                "public_keys": [{"public_key": pub_key}],
            },
            tok=tok,
        )

        signed = sign_json(
            {"mxid": invitee, "token": invite_token},
            "magic.forest",
            signing_key,
        )

        event_dict: JsonDict = {
            "type": EventTypes.Member,
            "room_id": room_id,
            "sender": user_id,
            "state_key": invitee,
            "origin_server_ts": 12345,
            "unsigned": {"spoofed": True},
            "redacts": "$some_event",
            "msc4354_sticky": {"duration_ms": 60000},
            "content": {
                "membership": "invite",
                "reason": "spoofed invite reason",
                "extra_key": "should be stripped",
                "third_party_invite": {
                    "display_name": "spoofed display name",
                    "signed": {**signed, "unsigned": {"spoofed": True}},
                },
            },
        }

        async def fake_send_invite(
            destination: str, room_id: str, pdu: EventBase, context: object
        ) -> EventBase:
            return pdu

        with patch.object(
            self.handler.federation_client, "send_invite", side_effect=fake_send_invite
        ):
            self.get_success(
                self.handler.on_exchange_third_party_invite_request(
                    origin="example.org", room_id=room_id, event_dict=event_dict
                )
            )

        invite_event = self.get_success(
            self.hs.get_storage_controllers().state.get_current_state_event(
                room_id, EventTypes.Member, invitee
            )
        )
        assert invite_event is not None
        self.assertEqual(invite_event.type, EventTypes.Member)
        self.assertEqual(invite_event.sender, user_id)
        self.assertEqual(invite_event.state_key, invitee)
        self.assertNotEqual(invite_event.origin_server_ts, 12345)
        self.assertNotIn("spoofed", invite_event.unsigned)
        self.assertNotIn("redacts", invite_event)
        self.assertNotIn("msc4354_sticky", invite_event)
        self.assertEqual(
            dict(invite_event.content),
            {
                "membership": "invite",
                "third_party_invite": {
                    "display_name": "alice@example.org",
                    "signed": signed,
                },
            },
        )

    def test_exchange_third_party_invite_forwards_to_sender_for_v12_room(
        self,
    ) -> None:
        """When we are not resident in the room, a 3pid invite is forwarded to
        a remote server for exchange. Pre-v12 room IDs encode the resident
        server's domain, but v12+ room IDs are a content hash with no domain,
        so the room ID must not be treated as a destination as doing so raises
        an invalid-destination error and aborts the exchange.

        Regression test for 3pid invites over federation failing intermittently
        in v12 rooms.
        """
        sender_user_id = "@sender:remote.example.com"
        # A v12-style room ID: a reference hash with no ":domain" suffix.
        room_id = "!somereferencehashwithnodomain"

        # Pretend we're not in the room so we take the "forward to a remote
        # server" branch.
        self.handler._event_auth_handler.is_host_in_room = AsyncMock(  # type: ignore[method-assign]
            return_value=False
        )
        forward = AsyncMock(return_value=None)
        self.handler.federation_client.forward_third_party_invite = forward  # type: ignore[method-assign]

        self.get_success(
            self.handler.exchange_third_party_invite(
                sender_user_id=sender_user_id,
                target_user_id="@target:localhost",
                room_id=room_id,
                signed={"mxid": "@target:localhost", "token": "sometoken"},
            )
        )

        forward.assert_called_once()
        destinations = forward.call_args.args[0]
        # Only the sender's server is a valid destination; the domainless room
        # ID must not be misinterpreted as one.
        self.assertEqual(destinations, {"remote.example.com"})
        self.assertNotIn(room_id, destinations)

    def test_rejected_message_event_state(self) -> None:
        """
        Check that we store the state group correctly for rejected non-state events.

        Regression test for https://github.com/matrix-org/synapse/issues/6289.
        """
        OTHER_SERVER = "otherserver"
        OTHER_USER = "@otheruser:" + OTHER_SERVER

        # create the room
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")
        room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)
        room_version = self.get_success(self.store.get_room_version(room_id))

        # pretend that another server has joined
        join_event = self._build_and_send_join_event(OTHER_SERVER, OTHER_USER, room_id)

        # check the state group
        sg = self.get_success(
            self.store._get_state_group_for_event(join_event.event_id)
        )

        # build and send an event which will be rejected
        ev = make_test_pdu_event(
            {
                "type": EventTypes.Message,
                "content": {},
                "room_id": room_id,
                "sender": "@yetanotheruser:" + OTHER_SERVER,
                "depth": join_event.depth + 1,
                "prev_events": [join_event.event_id],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )

        self.get_success(
            self.hs.get_federation_event_handler().on_receive_pdu(OTHER_SERVER, ev)
        )

        # that should have been rejected
        e = self.get_success(self.store.get_event(ev.event_id, allow_rejected=True))
        self.assertIsNotNone(e.rejected_reason)

        # ... and the state group should be the same as before
        sg2 = self.get_success(self.store._get_state_group_for_event(ev.event_id))

        self.assertEqual(sg, sg2)

    def test_rejected_state_event_state(self) -> None:
        """
        Check that we store the state group correctly for rejected state events.

        Regression test for https://github.com/matrix-org/synapse/issues/6289.
        """
        OTHER_SERVER = "otherserver"
        OTHER_USER = "@otheruser:" + OTHER_SERVER

        # create the room
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")
        room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)
        room_version = self.get_success(self.store.get_room_version(room_id))

        # pretend that another server has joined
        join_event = self._build_and_send_join_event(OTHER_SERVER, OTHER_USER, room_id)

        # check the state group
        sg = self.get_success(
            self.store._get_state_group_for_event(join_event.event_id)
        )

        # build and send an event which will be rejected
        ev = make_test_pdu_event(
            {
                "type": "org.matrix.test",
                "state_key": "test_key",
                "content": {},
                "room_id": room_id,
                "sender": "@yetanotheruser:" + OTHER_SERVER,
                "depth": join_event.depth + 1,
                "prev_events": [join_event.event_id],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )

        self.get_success(
            self.hs.get_federation_event_handler().on_receive_pdu(OTHER_SERVER, ev)
        )

        # that should have been rejected
        e = self.get_success(self.store.get_event(ev.event_id, allow_rejected=True))
        self.assertIsNotNone(e.rejected_reason)

        # ... and the state group should be the same as before
        sg2 = self.get_success(self.store._get_state_group_for_event(ev.event_id))

        self.assertEqual(sg, sg2)

    def test_backfill_ignores_known_events(self) -> None:
        """
        Tests that events that we already know about are ignored when backfilling.
        """
        # Set up users
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")

        other_server = "otherserver"
        other_user = "@otheruser:" + other_server

        # Create a room to backfill events into
        room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)
        room_version = self.get_success(self.store.get_room_version(room_id))

        # Build an event to backfill
        event = make_test_pdu_event(
            {
                "type": EventTypes.Message,
                "content": {"body": "hello world", "msgtype": "m.text"},
                "room_id": room_id,
                "sender": other_user,
                "depth": 32,
                "prev_events": [],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )

        # Ensure the event is not already in the DB
        self.get_failure(
            self.store.get_event(event.event_id),
            NotFoundError,
        )

        # Backfill the event and check that it has entered the DB.

        # We mock out the FederationClient.backfill method, to pretend that a remote
        # server has returned our fake event.
        federation_client_backfill_mock = AsyncMock(return_value=[event])
        self.hs.get_federation_client().backfill = federation_client_backfill_mock  # type: ignore[method-assign]

        # We also mock the persist method with a side effect of itself. This allows us
        # to track when it has been called while preserving its function.
        persist_events_and_notify_mock = Mock(
            side_effect=self.hs.get_federation_event_handler().persist_events_and_notify
        )
        self.hs.get_federation_event_handler().persist_events_and_notify = (  # type: ignore[method-assign]
            persist_events_and_notify_mock
        )

        # Small side-tangent. We populate the event cache with the event, even though
        # it is not yet in the DB. This is an invalid scenario that can currently occur
        # due to not properly invalidating the event cache.
        # See https://github.com/matrix-org/synapse/issues/13476.
        #
        # As a result, backfill should not rely on the event cache to check whether
        # we already have an event in the DB.
        # TODO: Remove this bit when the event cache is properly invalidated.
        cache_entry = EventCacheEntry(
            event=event,
            redacted_event=None,
        )
        self.store._get_event_cache.set_local((event.event_id,), cache_entry)

        # We now call FederationEventHandler.backfill (a separate method) to trigger
        # a backfill request. It should receive the fake event.
        self.get_success(
            self.hs.get_federation_event_handler().backfill(
                other_user,
                room_id,
                limit=10,
                extremities=[],
            )
        )

        # Check that our fake event was persisted.
        persist_events_and_notify_mock.assert_called_once()
        persist_events_and_notify_mock.reset_mock()

        # Now we repeat the backfill, having the homeserver receive the fake event
        # again.
        self.get_success(
            self.hs.get_federation_event_handler().backfill(
                other_user,
                room_id,
                limit=10,
                extremities=[],
            ),
        )

        # This time, we expect no event persistence to have occurred, as we already
        # have this event.
        persist_events_and_notify_mock.assert_not_called()

    @unittest.override_config(
        {"rc_invites": {"per_user": {"per_second": 0.5, "burst_count": 3}}}
    )
    def test_invite_by_user_ratelimit(self) -> None:
        """Tests that invites from federation to a particular user are
        actually rate-limited.
        """
        other_server = "otherserver"
        other_user = "@otheruser:" + other_server

        # create the room
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")

        def create_invite() -> EventBase:
            room_id = self.helper.create_room_as(room_creator=user_id, tok=tok)
            room_version = self.get_success(self.store.get_room_version(room_id))
            return make_test_pdu_event(
                {
                    "type": EventTypes.Member,
                    "content": {"membership": "invite"},
                    "room_id": room_id,
                    "sender": other_user,
                    "state_key": "@user:test",
                    "depth": 32,
                    "prev_events": [],
                    "auth_events": [],
                    "origin_server_ts": self.clock.time_msec(),
                },
                room_version,
            )

        for _ in range(3):
            event = create_invite()
            self.get_success(
                self.handler.on_invite_request(
                    origin=other_server,
                    event=event,
                    room_version=event.room_version,
                )
            )

        event = create_invite()
        self.get_failure(
            self.handler.on_invite_request(
                origin=other_server,
                event=event,
                room_version=event.room_version,
            ),
            exc=LimitExceededError,
        )

    @parameterized.expand([(True,), (False,)])
    def test_invite_answering_knock_has_knock_as_prev_content(
        self, cites_knock: bool
    ) -> None:
        """An out-of-band invite which answers the user's knock on a remote room
        has the knock as `prev_content` and `prev_sender`, but only if it cites the
        knock in its auth events.
        """
        other_server = "otherserver"
        user_id = self.register_user("kermit", "test")
        room_id = "!remote:" + other_server
        room_version = RoomVersions.V10

        # Persist the user's knock as an out-of-band membership, as `do_knock` does.
        self.get_success(
            self.store.maybe_store_room_on_outlier_membership(
                room_id=room_id, room_version=room_version
            )
        )
        knock = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": Membership.KNOCK},
                "room_id": room_id,
                "sender": user_id,
                "state_key": user_id,
                "depth": 10,
                "prev_events": [],
                "auth_events": [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )
        knock.internal_metadata.outlier = True
        knock.internal_metadata.out_of_band_membership = True
        self.get_success(
            self.hs.get_federation_event_handler().persist_events_and_notify(
                room_id,
                [(knock, EventContext.for_outlier(self.hs.get_storage_controllers()))],
            )
        )

        invite = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": Membership.INVITE},
                "room_id": room_id,
                "sender": "@otheruser:" + other_server,
                "state_key": user_id,
                "depth": 11,
                "prev_events": [],
                "auth_events": [knock.event_id] if cites_knock else [],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )
        self.get_success(
            self.handler.on_invite_request(
                origin=other_server, event=invite, room_version=room_version
            )
        )

        # Read the invite back from the database rather than the event cache.
        self.store._get_event_cache.clear()
        stored_invite = self.get_success(
            self.store.get_event(invite.event_id, get_prev_content=True)
        )
        if cites_knock:
            self.assertEqual(stored_invite.unsigned["prev_content"], knock.content)
            self.assertEqual(stored_invite.unsigned["prev_sender"], user_id)
        else:
            self.assertNotIn("prev_content", stored_invite.unsigned)

    def _build_and_send_join_event(
        self, other_server: str, other_user: str, room_id: str
    ) -> EventBase:
        join_event = self.get_success(
            self.handler.on_make_join_request(other_server, room_id, other_user)
        )
        # the auth code requires that a signature exists, but doesn't check that
        # signature... go figure.
        join_event.signatures.update({other_server: {"x": "y"}})

        self.get_success(
            self.hs.get_federation_event_handler().on_send_membership_event(
                other_server, join_event
            )
        )

        # sanity-check: the room should show that the new user is a member
        r = self.get_success(self.store.get_partial_current_state_ids(room_id))
        self.assertEqual(r[(EventTypes.Member, other_user)], join_event.event_id)

        return join_event


class EventsDuringRemoteJoinTestCase(unittest.FederatingHomeserverTestCase):
    """
    The resident server sends an event over federation while we are still joining
    the room: right after it accepted our `/send_join`, before we have persisted the
    join.
    """

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self._federation_http_client = Mock()
        return self.setup_test_homeserver(
            federation_http_client=self._federation_http_client
        )

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.store = hs.get_datastores().main
        self.user_id = self.register_user("alice", "password")
        self.tok = self.login("alice", "password")

    def _join_while_the_resident_sends_a_message(self) -> EventBase:
        """Join a remote room; returns the message it sent during the join."""
        helper = RemoteJoinHelper(self, self._federation_http_client)
        federation_server = self.hs.get_federation_server()
        sent: list[EventBase] = []

        async def send_message(join_event: EventBase) -> None:
            message = helper.make_remote_message(join_event, "Welcome!")
            sent.append(message)
            await federation_server.on_incoming_transaction(
                self.OTHER_SERVER_NAME,
                "txn-during-join",
                self.hs.hostname,
                {
                    "origin": self.OTHER_SERVER_NAME,
                    "origin_server_ts": self.clock.time_msec(),
                    "pdus": [message.get_pdu_json()],
                    "edus": [],
                },
            )
            # Give the inbound event handling time to run while the join is still
            # in flight.
            await self.clock.sleep(Duration(seconds=1))

        helper.join(self.user_id, self.tok, on_send_join=send_message)
        # The message waits in the staging area until the periodic check for old
        # staged events picks it up, at most a minute after the join.
        self.reactor.advance(61)
        return sent[0]

    def _assert_persisted(self, event: EventBase) -> None:
        self.assertIsNotNone(
            self.get_success(self.store.get_event(event.event_id, allow_none=True)),
            "the event sent during the join was dropped",
        )

    def test_event_during_join(self) -> None:
        """The event waits in the staging area and is persisted after the join."""
        message = self._join_while_the_resident_sends_a_message()
        self._assert_persisted(message)


class EventsDuringRemoteJoinWithWorkersTestCase(
    BaseMultiWorkerStreamTestCase, unittest.FederatingHomeserverTestCase
):
    """
    As `EventsDuringRemoteJoinTestCase`, with a worker that handles inbound
    federation while the main process joins. The worker doesn't see the main
    process's `room_queues`: without the join holding the room's inbound event lock,
    it drops the event, as we're not in the room yet.
    """

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self._federation_http_client = Mock()
        return self.setup_test_homeserver(
            federation_http_client=self._federation_http_client
        )

    def create_test_resource(self) -> ReplicationRestResource:
        resource = super().create_test_resource()
        # The federation API too: the remote server invites us before the join.
        register_federation_servlets(
            self.hs,
            resource=resource,
            authenticator=Authenticator(self.hs),
            ratelimiter=self.hs.get_federation_ratelimiter(),
        )
        return resource

    def test_event_during_join_handled_by_a_worker(self) -> None:
        worker_hs = self.make_worker_hs(
            "synapse.app.generic_worker",
            {"worker_name": "federation_inbound1"},
            federation_http_client=Mock(),
        )
        user_id = self.register_user("alice", "password")
        tok = self.login("alice", "password")

        helper = RemoteJoinHelper(self, self._federation_http_client)
        sent: list[EventBase] = []

        async def send_message(join_event: EventBase) -> None:
            message = helper.make_remote_message(join_event, "Welcome!")
            sent.append(message)
            await worker_hs.get_federation_server().on_incoming_transaction(
                self.OTHER_SERVER_NAME,
                "txn-during-join",
                self.hs.hostname,
                {
                    "origin": self.OTHER_SERVER_NAME,
                    "origin_server_ts": self.clock.time_msec(),
                    "pdus": [message.get_pdu_json()],
                    "edus": [],
                },
            )
            await self.clock.sleep(Duration(seconds=1))

        helper.join(user_id, tok, on_send_join=send_message)
        # The worker's periodic check for old staged events picks the message up,
        # at most a minute after the join.
        self.reactor.advance(60)
        # But it still schedules it on the next tick, so we need to tick
        # the reactor a second time
        self.reactor.advance(1)
        self.replicate()

        self.assertIsNotNone(
            self.get_success(
                self.hs.get_datastores().main.get_event(
                    sent[0].event_id, allow_none=True
                )
            ),
            "the event sent during the join was dropped",
        )


class EventFromPduTestCase(TestCase):
    def test_valid_json(self) -> None:
        """Valid JSON should be turned into an event."""
        ev = make_test_pdu_event(
            {
                "type": EventTypes.Message,
                "content": {"bool": True, "null": None, "int": 1, "str": "foobar"},
                "room_id": "!room:test",
                "sender": "@user:test",
                "depth": 1,
                "prev_events": [],
                "auth_events": [],
                "origin_server_ts": 1234,
            },
            RoomVersions.V6,
        )

        self.assertIsInstance(ev, EventBase)

    def test_invalid_numbers(self) -> None:
        """Invalid values for an integer should be rejected, all floats should be rejected."""
        for value in [
            -(2**53),
            2**53,
            1.0,
            float("inf"),
            float("-inf"),
            float("nan"),
        ]:
            with self.assertRaises(SynapseError):
                make_test_pdu_event(
                    {
                        "type": EventTypes.Message,
                        "content": {"foo": value},
                        "room_id": "!room:test",
                        "sender": "@user:test",
                        "depth": 1,
                        "prev_events": [],
                        "auth_events": [],
                        "origin_server_ts": 1234,
                    },
                    RoomVersions.V6,
                )

    def test_invalid_nested(self) -> None:
        """List and dictionaries are recursively searched."""
        with self.assertRaises(SynapseError):
            make_test_pdu_event(
                {
                    "type": EventTypes.Message,
                    "content": {"foo": [{"bar": 2**56}]},
                    "room_id": "!room:test",
                    "sender": "@user:test",
                    "depth": 1,
                    "prev_events": [],
                    "auth_events": [],
                    "origin_server_ts": 1234,
                },
                RoomVersions.V6,
            )


class PartialJoinTestCase(unittest.FederatingHomeserverTestCase):
    def test_failed_partial_join_is_clean(self) -> None:
        """
        Tests that, when failing to partial-join a room, we don't get stuck with
        a partial-state flag on a room.
        """

        fed_handler = self.hs.get_federation_handler()
        fed_client = fed_handler.federation_client

        room_id = "!room:example.com"

        EVENT_CREATE = make_test_event(
            {
                "room_id": room_id,
                "type": "m.room.create",
                "sender": "@kristina:example.com",
                "state_key": "",
                "depth": 0,
                "content": {"creator": "@kristina:example.com", "room_version": "10"},
                "auth_events": [],
                "origin_server_ts": 1,
            },
            room_version=RoomVersions.V10,
        )
        EVENT_CREATOR_MEMBERSHIP = make_test_event(
            {
                "room_id": room_id,
                "type": "m.room.member",
                "sender": "@kristina:example.com",
                "state_key": "@kristina:example.com",
                "content": {"membership": "join"},
                "depth": 1,
                "prev_events": [EVENT_CREATE.event_id],
                "auth_events": [EVENT_CREATE.event_id],
                "origin_server_ts": 1,
            },
            room_version=RoomVersions.V10,
        )
        EVENT_INVITATION_MEMBERSHIP = make_test_event(
            {
                "room_id": room_id,
                "type": "m.room.member",
                "sender": "@kristina:example.com",
                "state_key": "@alice:test",
                "content": {"membership": "invite"},
                "depth": 2,
                "prev_events": [EVENT_CREATOR_MEMBERSHIP.event_id],
                "auth_events": [
                    EVENT_CREATE.event_id,
                    EVENT_CREATOR_MEMBERSHIP.event_id,
                ],
                "origin_server_ts": 1,
            },
            room_version=RoomVersions.V10,
        )
        membership_event = make_test_event(
            {
                "room_id": room_id,
                "type": "m.room.member",
                "sender": "@alice:test",
                "state_key": "@alice:test",
                "content": {"membership": "join"},
                "prev_events": [EVENT_INVITATION_MEMBERSHIP.event_id],
            },
            RoomVersions.V10,
        )
        mock_make_membership_event = AsyncMock(
            return_value=(
                "example.com",
                membership_event,
                RoomVersions.V10,
            )
        )
        mock_send_join = AsyncMock(
            return_value=SendJoinResult(
                membership_event,
                "example.com",
                state=[
                    EVENT_CREATE,
                    EVENT_CREATOR_MEMBERSHIP,
                    EVENT_INVITATION_MEMBERSHIP,
                ],
                auth_chain=[
                    EVENT_CREATE,
                    EVENT_CREATOR_MEMBERSHIP,
                    EVENT_INVITATION_MEMBERSHIP,
                ],
                partial_state=True,
                servers_in_room={"example.com"},
                state_dag=None,
            )
        )

        with (
            patch.object(
                fed_client, "make_membership_event", mock_make_membership_event
            ),
            patch.object(fed_client, "send_join", mock_send_join),
        ):
            # Join and check that our join event is rejected
            # (The join event is rejected because it doesn't have any signatures)
            join_exc = self.get_failure(
                fed_handler.do_invite_join(["example.com"], room_id, "@alice:test", {}),
                SynapseError,
            )
        self.assertIn("Join event was rejected", str(join_exc))

        store = self.hs.get_datastores().main

        # Check that we don't have a left-over partial_state entry.
        self.assertFalse(
            self.get_success(store.is_partial_state_room(room_id)),
            f"Stale partial-stated room flag left over for {room_id} after a"
            f" failed do_invite_join!",
        )

    def test_duplicate_partial_state_room_syncs(self) -> None:
        """
        Tests that concurrent partial state syncs are not started for the same room.
        """
        is_partial_state = True
        end_sync: "Deferred[None]" = Deferred()

        async def is_partial_state_room(room_id: str) -> bool:
            return is_partial_state

        async def sync_partial_state_room(
            initial_destination: str | None,
            other_destinations: Collection[str],
            room_id: str,
        ) -> None:
            nonlocal end_sync
            try:
                await end_sync
            finally:
                end_sync = Deferred()

        mock_is_partial_state_room = Mock(side_effect=is_partial_state_room)
        mock_sync_partial_state_room = Mock(side_effect=sync_partial_state_room)

        fed_handler = self.hs.get_federation_handler()
        store = self.hs.get_datastores().main

        with (
            patch.object(
                fed_handler, "_sync_partial_state_room", mock_sync_partial_state_room
            ),
            patch.object(store, "is_partial_state_room", mock_is_partial_state_room),
        ):
            # Start the partial state sync.
            fed_handler._start_partial_state_room_sync("hs1", {"hs2"}, "room_id")
            self.assertEqual(mock_sync_partial_state_room.call_count, 1)

            # Try to start another partial state sync.
            # Nothing should happen.
            fed_handler._start_partial_state_room_sync("hs3", {"hs2"}, "room_id")
            self.assertEqual(mock_sync_partial_state_room.call_count, 1)

            # End the partial state sync
            is_partial_state = False
            end_sync.callback(None)

            # The partial state sync should not be restarted.
            self.assertEqual(mock_sync_partial_state_room.call_count, 1)

            # The next attempt to start the partial state sync should work.
            is_partial_state = True
            fed_handler._start_partial_state_room_sync("hs3", {"hs2"}, "room_id")
            self.assertEqual(mock_sync_partial_state_room.call_count, 2)

    def test_partial_state_room_sync_restart(self) -> None:
        """
        Tests that partial state syncs are restarted when a second partial state sync
        was deduplicated and the first partial state sync fails.
        """
        is_partial_state = True
        end_sync: "Deferred[None]" = Deferred()

        async def is_partial_state_room(room_id: str) -> bool:
            return is_partial_state

        async def sync_partial_state_room(
            initial_destination: str | None,
            other_destinations: Collection[str],
            room_id: str,
        ) -> None:
            nonlocal end_sync
            try:
                await end_sync
            finally:
                end_sync = Deferred()

        mock_is_partial_state_room = Mock(side_effect=is_partial_state_room)
        mock_sync_partial_state_room = Mock(side_effect=sync_partial_state_room)

        fed_handler = self.hs.get_federation_handler()
        store = self.hs.get_datastores().main

        with (
            patch.object(
                fed_handler, "_sync_partial_state_room", mock_sync_partial_state_room
            ),
            patch.object(store, "is_partial_state_room", mock_is_partial_state_room),
        ):
            # Start the partial state sync.
            fed_handler._start_partial_state_room_sync("hs1", {"hs2"}, "room_id")
            self.assertEqual(mock_sync_partial_state_room.call_count, 1)

            # Fail the partial state sync.
            # The partial state sync should not be restarted.
            end_sync.errback(Exception("Failed to request /state_ids"))
            self.assertEqual(mock_sync_partial_state_room.call_count, 1)

            # Start the partial state sync again.
            fed_handler._start_partial_state_room_sync("hs1", {"hs2"}, "room_id")
            self.assertEqual(mock_sync_partial_state_room.call_count, 2)

            # Deduplicate another partial state sync.
            fed_handler._start_partial_state_room_sync("hs3", {"hs2"}, "room_id")
            self.assertEqual(mock_sync_partial_state_room.call_count, 2)

            # Fail the partial state sync.
            # It should restart with the latest parameters.
            end_sync.errback(Exception("Failed to request /state_ids"))
            self.assertEqual(mock_sync_partial_state_room.call_count, 3)
            mock_sync_partial_state_room.assert_called_with(
                initial_destination="hs3",
                other_destinations={"hs2"},
                room_id="room_id",
            )
