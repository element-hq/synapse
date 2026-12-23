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
import json
import logging

import attr
from parameterized import parameterized

from twisted.internet.defer import Deferred
from twisted.internet.testing import MemoryReactor

import synapse.rest.admin
from synapse.api.constants import (
    EventContentFields,
    EventTypes,
    JoinRules,
    Membership,
    ReceiptTypes,
    RelationTypes,
)
from synapse.api.room_versions import RoomVersions
from synapse.config.server_announcements import ServerAnnouncementRoom
from synapse.events import EventBase
from synapse.events.snapshot import EventContext
from synapse.handlers.server_announcements import SYNTHETIC_JOIN_EVENT_ID_PREFIX
from synapse.rest.client import (
    account_data,
    devices,
    knock,
    login,
    read_marker,
    receipts,
    room,
    sync,
    tags,
)
from synapse.server import HomeServer
from synapse.types import (
    JsonDict,
    RoomStreamToken,
    StateKey,
    StateMap,
    StreamKeyType,
    StreamToken,
)
from synapse.util.clock import Clock

from tests import unittest
from tests.federation.transport.test_knocking import (
    KnockingStrippedStateEventHelperMixin,
)
from tests.rest.client.test_rooms import make_request_with_cancellation_test
from tests.server import FakeChannel, TimedOutException
from tests.test_utils.event_builders import make_test_pdu_event
from tests.test_utils.event_injection import (
    inject_event,
    inject_member_event,
    persist_message_and_state_event_in_one_batch,
)

logger = logging.getLogger(__name__)


class FilterTestCase(unittest.HomeserverTestCase):
    user_id = "@apple:test"
    servlets = [
        synapse.rest.admin.register_servlets_for_client_rest_resource,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def test_sync_argless(self) -> None:
        channel = self.make_request("GET", "/sync")

        self.assertEqual(channel.code, 200)
        self.assertIn("next_batch", channel.json_body)


class SyncFilterTestCase(unittest.HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets_for_client_rest_resource,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def test_sync_filter_labels(self) -> None:
        """Test that we can filter by a label."""
        sync_filter = json.dumps(
            {
                "room": {
                    "timeline": {
                        "types": [EventTypes.Message],
                        "org.matrix.labels": ["#fun"],
                    }
                }
            }
        )

        events = self._test_sync_filter_labels(sync_filter)

        self.assertEqual(len(events), 2, [event["content"] for event in events])
        self.assertEqual(events[0]["content"]["body"], "with right label", events[0])
        self.assertEqual(events[1]["content"]["body"], "with right label", events[1])

    def test_sync_filter_not_labels(self) -> None:
        """Test that we can filter by the absence of a label."""
        sync_filter = json.dumps(
            {
                "room": {
                    "timeline": {
                        "types": [EventTypes.Message],
                        "org.matrix.not_labels": ["#fun"],
                    }
                }
            }
        )

        events = self._test_sync_filter_labels(sync_filter)

        self.assertEqual(len(events), 3, [event["content"] for event in events])
        self.assertEqual(events[0]["content"]["body"], "without label", events[0])
        self.assertEqual(events[1]["content"]["body"], "with wrong label", events[1])
        self.assertEqual(
            events[2]["content"]["body"], "with two wrong labels", events[2]
        )

    def test_sync_filter_labels_not_labels(self) -> None:
        """Test that we can filter by both a label and the absence of another label."""
        sync_filter = json.dumps(
            {
                "room": {
                    "timeline": {
                        "types": [EventTypes.Message],
                        "org.matrix.labels": ["#work"],
                        "org.matrix.not_labels": ["#notfun"],
                    }
                }
            }
        )

        events = self._test_sync_filter_labels(sync_filter)

        self.assertEqual(len(events), 1, [event["content"] for event in events])
        self.assertEqual(events[0]["content"]["body"], "with wrong label", events[0])

    def _test_sync_filter_labels(self, sync_filter: str) -> list[JsonDict]:
        user_id = self.register_user("kermit", "test")
        tok = self.login("kermit", "test")

        room_id = self.helper.create_room_as(user_id, tok=tok)

        self.helper.send_event(
            room_id=room_id,
            type=EventTypes.Message,
            content={
                "msgtype": "m.text",
                "body": "with right label",
                EventContentFields.LABELS: ["#fun"],
            },
            tok=tok,
        )

        self.helper.send_event(
            room_id=room_id,
            type=EventTypes.Message,
            content={"msgtype": "m.text", "body": "without label"},
            tok=tok,
        )

        self.helper.send_event(
            room_id=room_id,
            type=EventTypes.Message,
            content={
                "msgtype": "m.text",
                "body": "with wrong label",
                EventContentFields.LABELS: ["#work"],
            },
            tok=tok,
        )

        self.helper.send_event(
            room_id=room_id,
            type=EventTypes.Message,
            content={
                "msgtype": "m.text",
                "body": "with two wrong labels",
                EventContentFields.LABELS: ["#work", "#notfun"],
            },
            tok=tok,
        )

        self.helper.send_event(
            room_id=room_id,
            type=EventTypes.Message,
            content={
                "msgtype": "m.text",
                "body": "with right label",
                EventContentFields.LABELS: ["#fun"],
            },
            tok=tok,
        )

        channel = self.make_request(
            "GET", "/sync?filter=%s" % sync_filter, access_token=tok
        )
        self.assertEqual(channel.code, 200, channel.result)

        return channel.json_body["rooms"]["join"][room_id]["timeline"]["events"]


class SyncTypingTests(unittest.HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets_for_client_rest_resource,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]
    user_id = True
    hijack_auth = False

    def test_sync_backwards_typing(self) -> None:
        """
        If the typing serial goes backwards and the typing handler is then reset
        (such as when the master restarts and sets the typing serial to 0), we
        do not incorrectly return typing information that had a serial greater
        than the now-reset serial.
        """
        typing_url = "/rooms/%s/typing/%s?access_token=%s"
        sync_url = "/sync?timeout=3000000&access_token=%s&since=%s"

        # Register the user who gets notified
        user_id = self.register_user("user", "pass")
        access_token = self.login("user", "pass")

        # Register the user who sends the message
        other_user_id = self.register_user("otheruser", "pass")
        other_access_token = self.login("otheruser", "pass")

        # Create a room
        room = self.helper.create_room_as(user_id, tok=access_token)

        # Invite the other person
        self.helper.invite(room=room, src=user_id, tok=access_token, targ=other_user_id)

        # The other user joins
        self.helper.join(room=room, user=other_user_id, tok=other_access_token)

        # The other user sends some messages
        self.helper.send(room, body="Hi!", tok=other_access_token)
        self.helper.send(room, body="There!", tok=other_access_token)

        # Start typing.
        channel = self.make_request(
            "PUT",
            typing_url % (room, other_user_id, other_access_token),
            b'{"typing": true, "timeout": 30000}',
        )
        self.assertEqual(200, channel.code)

        channel = self.make_request("GET", "/sync?access_token=%s" % (access_token,))
        self.assertEqual(200, channel.code)
        next_batch = channel.json_body["next_batch"]

        # Stop typing.
        channel = self.make_request(
            "PUT",
            typing_url % (room, other_user_id, other_access_token),
            b'{"typing": false}',
        )
        self.assertEqual(200, channel.code)

        # Start typing.
        channel = self.make_request(
            "PUT",
            typing_url % (room, other_user_id, other_access_token),
            b'{"typing": true, "timeout": 30000}',
        )
        self.assertEqual(200, channel.code)

        # Should return immediately
        channel = self.make_request("GET", sync_url % (access_token, next_batch))
        self.assertEqual(200, channel.code)
        next_batch = channel.json_body["next_batch"]

        # Reset typing serial back to 0, as if the master had.
        typing = self.hs.get_typing_handler()
        typing._latest_room_serial = 0

        # Since it checks the state token, we need some state to update to
        # invalidate the stream token.
        self.helper.send(room, body="There!", tok=other_access_token)

        channel = self.make_request("GET", sync_url % (access_token, next_batch))
        self.assertEqual(200, channel.code)
        next_batch = channel.json_body["next_batch"]

        # Clear the typing information, so that it doesn't think everything is
        # in the future. This happens automatically when the typing stream
        # resets.
        typing._reset()

        # Nothing new, so we time out.
        with self.assertRaises(TimedOutException):
            self.make_request("GET", sync_url % (access_token, next_batch))

        # Sync and start typing again.
        sync_channel = self.make_request(
            "GET", sync_url % (access_token, next_batch), await_result=False
        )
        self.assertFalse(sync_channel.is_finished())

        channel = self.make_request(
            "PUT",
            typing_url % (room, other_user_id, other_access_token),
            b'{"typing": true, "timeout": 30000}',
        )
        self.assertEqual(200, channel.code)

        # Sync should now return.
        sync_channel.await_result()
        self.assertEqual(200, sync_channel.code)
        next_batch = sync_channel.json_body["next_batch"]


class SyncKnockTestCase(KnockingStrippedStateEventHelperMixin):
    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
        knock.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.url = "/sync?since=%s"
        self.next_batch = "s0"

        # Register the first user (used to create the room to knock on).
        self.user_id = self.register_user("kermit", "monkey")
        self.tok = self.login("kermit", "monkey")

        # Create the room we'll knock on.
        self.room_id = self.helper.create_room_as(
            self.user_id,
            is_public=False,
            room_version="7",
            tok=self.tok,
        )

        # Register the second user (used to knock on the room).
        self.knocker = self.register_user("knocker", "monkey")
        self.knocker_tok = self.login("knocker", "monkey")

        # Perform an initial sync for the knocking user.
        channel = self.make_request(
            "GET",
            self.url % self.next_batch,
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # Store the next batch for the next request.
        self.next_batch = channel.json_body["next_batch"]

        # Set up some room state to test with.
        self.expected_room_state = self.send_example_state_events_to_room(
            hs, self.room_id, self.user_id
        )

    def test_knock_room_state(self) -> None:
        """Tests that /sync returns state from a room after knocking on it."""
        # Knock on a room
        channel = self.make_request(
            "POST",
            f"/_matrix/client/r0/knock/{self.room_id}",
            b"{}",
            self.knocker_tok,
        )
        self.assertEqual(200, channel.code, channel.result)

        # We expect to see the knock event in the stripped room state later
        self.expected_room_state[EventTypes.Member] = {
            "content": {"membership": "knock", "displayname": "knocker"},
            "state_key": "@knocker:test",
        }

        # Check that /sync includes stripped state from the room
        channel = self.make_request(
            "GET",
            self.url % self.next_batch,
            access_token=self.knocker_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # Extract the stripped room state events from /sync
        knock_entry = channel.json_body["rooms"]["knock"]
        room_state_events = knock_entry[self.room_id]["knock_state"]["events"]

        # Validate that the knock membership event came last
        self.assertEqual(room_state_events[-1]["type"], EventTypes.Member)

        # Validate the stripped room state events
        self.check_knock_room_state_against_room_state(
            room_state_events, self.expected_room_state
        )
        # Ensure the events have been stripped
        for event in room_state_events:
            self.assertNotIn("signatures", event)

        # MSC4319: `state` holds the full knock event
        knock_room = knock_entry[self.room_id]
        (knock,) = knock_room["state"]["events"]
        self.assertEqual(knock["type"], EventTypes.Member)
        self.assertEqual(knock["state_key"], self.knocker)
        self.assertEqual(knock["content"]["membership"], Membership.KNOCK)
        self.assertIn("event_id", knock)
        self.assertEqual(knock_room["org.matrix.msc4319.state"], knock_room["state"])


class SyncCreateEventInPrejoinStateTestCase(unittest.HomeserverTestCase):
    """MSC4311: Tests that m.room.create is present in invite_state and knock_state"""

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
        knock.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        return config

    def test_create_event_present_in_invite_state(self) -> None:
        """m.room.create must appear in invite_state."""
        inviter = self.register_user("inviter", "pass")
        inviter_tok = self.login("inviter", "pass")
        invitee = self.register_user("invitee", "pass")
        invitee_tok = self.login("invitee", "pass")

        room_id = self.helper.create_room_as(inviter, tok=inviter_tok)
        self.helper.invite(room=room_id, src=inviter, targ=invitee, tok=inviter_tok)

        channel = self.make_request("GET", "/sync", access_token=invitee_tok)
        self.assertEqual(channel.code, 200, channel.json_body)

        invite_state_events = channel.json_body["rooms"]["invite"][room_id][
            "invite_state"
        ]["events"]
        event_types = {stripped_event["type"] for stripped_event in invite_state_events}
        self.assertIn(EventTypes.Create, event_types)

    def test_create_event_present_in_knock_state(self) -> None:
        """m.room.create must appear in knock_state."""
        host = self.register_user("host", "pass")
        host_tok = self.login("host", "pass")
        knocker = self.register_user("knocker", "pass")
        knocker_tok = self.login("knocker", "pass")

        room_id = self.helper.create_room_as(
            host, is_public=False, room_version="7", tok=host_tok
        )
        self.helper.send_state(
            room_id,
            EventTypes.JoinRules,
            {"join_rule": JoinRules.KNOCK},
            tok=host_tok,
        )

        self.helper.knock(room_id, knocker, tok=knocker_tok)

        channel = self.make_request("GET", "/sync", access_token=knocker_tok)
        self.assertEqual(channel.code, 200, channel.json_body)

        knock_state_events = channel.json_body["rooms"]["knock"][room_id][
            "knock_state"
        ]["events"]
        event_types = {stripped_event["type"] for stripped_event in knock_state_events}
        self.assertIn(EventTypes.Create, event_types)


class SyncInviteKnockMemberEventTestCase(unittest.FederatingHomeserverTestCase):
    """MSC4319: invited and knocked rooms carry the full membership event under
    `state`."""

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
        knock.register_servlets,
    ]

    def test_remote_invite_answering_knock(self) -> None:
        """An out-of-band invite answering a knock on a remote room has the knock
        as `prev_content`."""
        knocker = self.register_user("knocker", "pass")
        knocker_tok = self.login("knocker", "pass")
        room_id = "!remote:" + self.OTHER_SERVER_NAME
        room_version = RoomVersions.V10

        # Persist the knock as an out-of-band membership, as `do_knock` does.
        store = self.hs.get_datastores().main
        self.get_success(
            store.maybe_store_room_on_outlier_membership(
                room_id=room_id, room_version=room_version
            )
        )
        knock = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": Membership.KNOCK},
                "room_id": room_id,
                "sender": knocker,
                "state_key": knocker,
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

        # The remote room accepts the knock by inviting the knocker.
        invite = make_test_pdu_event(
            {
                "type": EventTypes.Member,
                "content": {"membership": Membership.INVITE},
                "room_id": room_id,
                "sender": "@host:" + self.OTHER_SERVER_NAME,
                "state_key": knocker,
                "depth": 11,
                "prev_events": [],
                "auth_events": [knock.event_id],
                "origin_server_ts": self.clock.time_msec(),
            },
            room_version,
        )
        self.get_success(
            self.hs.get_federation_handler().on_invite_request(
                origin=self.OTHER_SERVER_NAME, event=invite, room_version=room_version
            )
        )

        channel = self.make_request("GET", "/sync", access_token=knocker_tok)
        self.assertEqual(channel.code, 200, channel.json_body)
        invite_room = channel.json_body["rooms"]["invite"][room_id]
        (synced_invite,) = invite_room["state"]["events"]
        self.assertEqual(invite_room["org.matrix.msc4319.state"], invite_room["state"])
        self.assertEqual(synced_invite["event_id"], invite.event_id)
        self.assertEqual(
            synced_invite["unsigned"]["prev_content"]["membership"], Membership.KNOCK
        )


class UnreadMessagesTestCase(unittest.HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        read_marker.register_servlets,
        room.register_servlets,
        sync.register_servlets,
        receipts.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["experimental_features"] = {
            "msc2654_enabled": True,
        }
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.url = "/sync?since=%s"
        self.next_batch = "s0"

        # Register the first user (used to check the unread counts).
        self.user_id = self.register_user("kermit", "monkey")
        self.tok = self.login("kermit", "monkey")

        # Create the room we'll check unread counts for.
        self.room_id = self.helper.create_room_as(self.user_id, tok=self.tok)

        # Register the second user (used to send events to the room).
        self.user2 = self.register_user("kermit2", "monkey")
        self.tok2 = self.login("kermit2", "monkey")

        # Change the power levels of the room so that the second user can send state
        # events.
        self.helper.send_state(
            self.room_id,
            EventTypes.PowerLevels,
            {
                "users": {self.user2: 100},
                "users_default": 0,
                "events": {
                    "m.room.name": 50,
                    "m.room.power_levels": 100,
                    "m.room.history_visibility": 100,
                    "m.room.canonical_alias": 50,
                    "m.room.avatar": 50,
                    "m.room.tombstone": 100,
                    "m.room.server_acl": 100,
                    "m.room.encryption": 100,
                },
                "events_default": 0,
                "state_default": 50,
                "ban": 50,
                "kick": 50,
                "redact": 50,
                "invite": 0,
            },
            tok=self.tok,
        )

    def test_unread_counts(self) -> None:
        """Tests that /sync returns the right value for the unread count (MSC2654)."""

        # Check that our own messages don't increase the unread count.
        self.helper.send(self.room_id, "hello", tok=self.tok)
        self._check_unread_count(0)

        # Join the new user and check that this doesn't increase the unread count.
        self.helper.join(room=self.room_id, user=self.user2, tok=self.tok2)
        self._check_unread_count(0)

        # Check that the new user sending a message increases our unread count.
        res = self.helper.send(self.room_id, "hello", tok=self.tok2)
        self._check_unread_count(1)

        # Send a read receipt to tell the server we've read the latest event.
        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/read_markers",
            {ReceiptTypes.READ: res["event_id"]},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check that the unread counter is back to 0.
        self._check_unread_count(0)

        # Check that private read receipts don't break unread counts
        res = self.helper.send(self.room_id, "hello", tok=self.tok2)
        self._check_unread_count(1)

        # Send a read receipt to tell the server we've read the latest event.
        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/receipt/{ReceiptTypes.READ_PRIVATE}/{res['event_id']}",
            {},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check that the unread counter is back to 0.
        self._check_unread_count(0)

        # Check that room name changes increase the unread counter.
        self.helper.send_state(
            self.room_id,
            "m.room.name",
            {"name": "my super room"},
            tok=self.tok2,
        )
        self._check_unread_count(1)

        # Check that room topic changes increase the unread counter.
        self.helper.send_state(
            self.room_id,
            "m.room.topic",
            {"topic": "welcome!!!"},
            tok=self.tok2,
        )
        self._check_unread_count(2)

        # Check that encrypted messages increase the unread counter.
        self.helper.send_event(self.room_id, EventTypes.Encrypted, {}, tok=self.tok2)
        self._check_unread_count(3)

        # Check that custom events with a body increase the unread counter.
        result = self.helper.send_event(
            self.room_id,
            "org.matrix.custom_type",
            {"body": "hello"},
            tok=self.tok2,
        )
        event_id = result["event_id"]
        self._check_unread_count(4)

        # Check that edits don't increase the unread counter.
        self.helper.send_event(
            room_id=self.room_id,
            type=EventTypes.Message,
            content={
                "body": "hello",
                "msgtype": "m.text",
                "m.relates_to": {
                    "rel_type": RelationTypes.REPLACE,
                    "event_id": event_id,
                },
            },
            tok=self.tok2,
        )
        self._check_unread_count(4)

        # Check that notices don't increase the unread counter.
        self.helper.send_event(
            room_id=self.room_id,
            type=EventTypes.Message,
            content={"body": "hello", "msgtype": "m.notice"},
            tok=self.tok2,
        )
        self._check_unread_count(4)

        # Check that tombstone events changes increase the unread counter.
        res1 = self.helper.send_state(
            self.room_id,
            EventTypes.Tombstone,
            {"replacement_room": "!someroom:test"},
            tok=self.tok2,
        )
        self._check_unread_count(5)
        res2 = self.helper.send(self.room_id, "hello", tok=self.tok2)

        # Make sure both m.read and m.read.private advance
        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/receipt/m.read/{res1['event_id']}",
            {},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self._check_unread_count(1)

        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/receipt/{ReceiptTypes.READ_PRIVATE}/{res2['event_id']}",
            {},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self._check_unread_count(0)

    # We test for all three receipt types that influence notification counts
    @parameterized.expand(
        [
            ReceiptTypes.READ,
            ReceiptTypes.READ_PRIVATE,
        ]
    )
    def test_read_receipts_only_go_down(self, receipt_type: str) -> None:
        # Join the new user
        self.helper.join(room=self.room_id, user=self.user2, tok=self.tok2)

        # Send messages
        res1 = self.helper.send(self.room_id, "hello", tok=self.tok2)
        res2 = self.helper.send(self.room_id, "hello", tok=self.tok2)

        # Read last event
        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/receipt/{ReceiptTypes.READ_PRIVATE}/{res2['event_id']}",
            {},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self._check_unread_count(0)

        # Make sure neither m.read nor m.read.private make the
        # read receipt go up to an older event
        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/receipt/{ReceiptTypes.READ_PRIVATE}/{res1['event_id']}",
            {},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self._check_unread_count(0)

        channel = self.make_request(
            "POST",
            f"/rooms/{self.room_id}/receipt/m.read/{res1['event_id']}",
            {},
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self._check_unread_count(0)

    def _check_unread_count(self, expected_count: int) -> None:
        """Syncs and compares the unread count with the expected value."""

        channel = self.make_request(
            "GET",
            self.url % self.next_batch,
            access_token=self.tok,
        )

        self.assertEqual(channel.code, 200, channel.json_body)

        room_entry = (
            channel.json_body.get("rooms", {}).get("join", {}).get(self.room_id, {})
        )
        self.assertEqual(
            room_entry.get("org.matrix.msc2654.unread_count", 0),
            expected_count,
            room_entry,
        )

        # Store the next batch for the next request.
        self.next_batch = channel.json_body["next_batch"]


class SyncCacheTestCase(unittest.HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def test_noop_sync_does_not_tightloop(self) -> None:
        """If the sync times out, we shouldn't cache the result

        Essentially a regression test for https://github.com/matrix-org/synapse/issues/8518.
        """
        self.user_id = self.register_user("kermit", "monkey")
        self.tok = self.login("kermit", "monkey")

        # we should immediately get an initial sync response
        channel = self.make_request("GET", "/sync", access_token=self.tok)
        self.assertEqual(channel.code, 200, channel.json_body)

        # now, make an incremental sync request, with a timeout
        next_batch = channel.json_body["next_batch"]
        channel = self.make_request(
            "GET",
            f"/sync?since={next_batch}&timeout=10000",
            access_token=self.tok,
            await_result=False,
        )
        # that should block for 10 seconds
        with self.assertRaises(TimedOutException):
            channel.await_result(timeout_ms=9900)
        channel.await_result(timeout_ms=200)
        self.assertEqual(channel.code, 200, channel.json_body)

        # we expect the next_batch in the result to be the same as before
        self.assertEqual(channel.json_body["next_batch"], next_batch)

        # another incremental sync should also block.
        channel = self.make_request(
            "GET",
            f"/sync?since={next_batch}&timeout=10000",
            access_token=self.tok,
            await_result=False,
        )
        # that should block for 10 seconds
        with self.assertRaises(TimedOutException):
            channel.await_result(timeout_ms=9900)
        channel.await_result(timeout_ms=200)
        self.assertEqual(channel.code, 200, channel.json_body)


# FIXME(unstable_state_after): Remove this whole test case after 2027-09-01
# and we drop support for the unstable variant of `state_after`
class SyncStateAfterTestCase(unittest.HomeserverTestCase):
    """
    Tests for the `use_state_after` opt-in on `/sync` (MSC4222, stable as of
    Matrix v1.16): the variant of the `state_after` field in the response should
    match the stable/unstable query parameter the client opted in with.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.user_id = self.register_user("user", "password")
        self.access_token = self.login(self.user_id, "password")
        self.room_id = self.helper.create_room_as(self.user_id, tok=self.access_token)

    def _sync_room_keys(self, query_string: str) -> set[str]:
        """Perform a sync with the given query string and return the keys of
        our room's response object."""
        channel = self.make_request(
            "GET",
            f"/sync{query_string}",
            access_token=self.access_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return set(channel.json_body["rooms"]["join"][self.room_id].keys())

    def test_state_without_opt_in(self) -> None:
        """By default, room state comes down under the `state` key."""
        room_keys = self._sync_room_keys("")
        self.assertIn("state", room_keys)
        self.assertNotIn("state_after", room_keys)
        self.assertNotIn("org.matrix.msc4222.state_after", room_keys)

    def test_state_after_stable_name(self) -> None:
        """Opting in with the stable query parameter gives the stable field name."""
        room_keys = self._sync_room_keys("?use_state_after=true")
        self.assertIn("state_after", room_keys)
        self.assertNotIn("state", room_keys)
        self.assertNotIn("org.matrix.msc4222.state_after", room_keys)

    def test_state_after_unstable_name(self) -> None:
        """Opting in with the unstable query parameter gives the unstable field
        name, for the transition period."""
        room_keys = self._sync_room_keys("?org.matrix.msc4222.use_state_after=true")
        self.assertIn("org.matrix.msc4222.state_after", room_keys)
        self.assertNotIn("state", room_keys)
        self.assertNotIn("state_after", room_keys)

    def test_state_after_both_names(self) -> None:
        """If a client opts in with both query parameters, the stable field name wins."""
        room_keys = self._sync_room_keys(
            "?use_state_after=true&org.matrix.msc4222.use_state_after=true"
        )
        self.assertIn("state_after", room_keys)
        self.assertNotIn("state", room_keys)
        self.assertNotIn("org.matrix.msc4222.state_after", room_keys)


class PresenceSyncTestCase(unittest.HomeserverTestCase):
    """
    Tests regarding the `presence` section of sync.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
    ]

    def test_non_compliant_remote_user_joining_not_in_presence(self) -> None:
        """A compliant and a non-compliant (grandfathered historical) remote user
        join a room alice is in. Alice's incremental sync only includes the
        presence of the compliant one.
        """
        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(alice_user_id, "correcthorse")
        room_id = self.helper.create_room_as(alice_user_id, tok=alice_access_token)

        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)
        next_batch = channel.json_body["next_batch"]

        compliant_user_id = "@john:remote"
        non_compliant_user_id = "@héllo:remote"
        for user_id in (compliant_user_id, non_compliant_user_id):
            self.get_success(
                inject_member_event(self.hs, room_id, user_id, Membership.JOIN)
            )

        channel = self.make_request(
            "GET", f"/sync?since={next_batch}", access_token=alice_access_token
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        presence_senders = [
            event["sender"] for event in channel.json_body["presence"]["events"]
        ]
        self.assertIn(compliant_user_id, presence_senders)
        self.assertNotIn(non_compliant_user_id, presence_senders)


class DeviceListSyncTestCase(unittest.HomeserverTestCase):
    """
    Tests regarding device list (`device_lists`) changes.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
        devices.register_servlets,
    ]

    def test_receiving_local_device_list_changes(self) -> None:
        """Tests that a local users that share a room receive each other's device list
        changes.
        """
        # Register two users
        test_device_id = "TESTDEVICE"
        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        bob_user_id = self.register_user("bob", "ponyponypony")
        bob_access_token = self.login(bob_user_id, "ponyponypony")

        # Create a room for them to coexist peacefully in
        new_room_id = self.helper.create_room_as(
            alice_user_id, is_public=True, tok=alice_access_token
        )
        self.assertIsNotNone(new_room_id)

        # Have Bob join the room
        self.helper.invite(
            new_room_id, alice_user_id, bob_user_id, tok=alice_access_token
        )
        self.helper.join(new_room_id, bob_user_id, tok=bob_access_token)

        # Now have Bob initiate an initial sync (in order to get a since token)
        channel = self.make_request(
            "GET",
            "/sync",
            access_token=bob_access_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        next_batch_token = channel.json_body["next_batch"]

        # ...and then an incremental sync. This should block until the sync stream is woken up,
        # which we hope will happen as a result of Alice updating their device list.
        bob_sync_channel = self.make_request(
            "GET",
            f"/sync?since={next_batch_token}&timeout=30000",
            access_token=bob_access_token,
            # Start the request, then continue on.
            await_result=False,
        )

        # Have alice update their device list
        channel = self.make_request(
            "PUT",
            f"/devices/{test_device_id}",
            {
                "display_name": "New Device Name",
            },
            access_token=alice_access_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check that bob's incremental sync contains the updated device list.
        # If not, the client would only receive the device list update on the
        # *next* sync.
        bob_sync_channel.await_result()
        self.assertEqual(bob_sync_channel.code, 200, bob_sync_channel.json_body)

        changed_device_lists = bob_sync_channel.json_body.get("device_lists", {}).get(
            "changed", []
        )
        self.assertIn(alice_user_id, changed_device_lists, bob_sync_channel.json_body)

    def test_not_receiving_local_device_list_changes(self) -> None:
        """Tests a local users DO NOT receive device updates from each other if they do not
        share a room.
        """
        # Register two users
        test_device_id = "TESTDEVICE"
        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        bob_user_id = self.register_user("bob", "ponyponypony")
        bob_access_token = self.login(bob_user_id, "ponyponypony")

        # These users do not share a room. They are lonely.

        # Have Bob initiate an initial sync (in order to get a since token)
        channel = self.make_request(
            "GET",
            "/sync",
            access_token=bob_access_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        next_batch_token = channel.json_body["next_batch"]

        # ...and then an incremental sync. This should block until the sync stream is woken up,
        # which we hope will happen as a result of Alice updating their device list.
        bob_sync_channel = self.make_request(
            "GET",
            f"/sync?since={next_batch_token}&timeout=1000",
            access_token=bob_access_token,
            # Start the request, then continue on.
            await_result=False,
        )

        # Have alice update their device list
        channel = self.make_request(
            "PUT",
            f"/devices/{test_device_id}",
            {
                "display_name": "New Device Name",
            },
            access_token=alice_access_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check that bob's incremental sync does not contain the updated device list.
        bob_sync_channel.await_result()
        self.assertEqual(bob_sync_channel.code, 200, bob_sync_channel.json_body)

        changed_device_lists = bob_sync_channel.json_body.get("device_lists", {}).get(
            "changed", []
        )
        self.assertNotIn(
            alice_user_id, changed_device_lists, bob_sync_channel.json_body
        )

    def test_user_with_no_rooms_receives_self_device_list_updates(self) -> None:
        """Tests that a user with no rooms still receives their own device list updates"""
        test_device_id = "TESTDEVICE"

        # Register a user and login, creating a device
        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        # Request an initial sync
        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)
        next_batch = channel.json_body["next_batch"]

        # Now, make an incremental sync request.
        # It won't return until something has happened
        incremental_sync_channel = self.make_request(
            "GET",
            f"/sync?since={next_batch}&timeout=30000",
            access_token=alice_access_token,
            await_result=False,
        )

        # Change our device's display name
        channel = self.make_request(
            "PUT",
            f"devices/{test_device_id}",
            {
                "display_name": "freeze ray",
            },
            access_token=alice_access_token,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        # The sync should now have returned
        incremental_sync_channel.await_result(timeout_ms=20000)
        self.assertEqual(incremental_sync_channel.code, 200, channel.json_body)

        # We should have received notification that the (user's) device has changed
        device_list_changes = incremental_sync_channel.json_body.get(
            "device_lists", {}
        ).get("changed", [])

        self.assertIn(
            alice_user_id, device_list_changes, incremental_sync_channel.json_body
        )

    def test_non_compliant_remote_user_not_in_device_list_changes(self) -> None:
        """A compliant and a non-compliant (grandfathered historical) remote user
        join, then leave, a room alice is in. Alice's incremental syncs only list
        the compliant one in `device_lists.changed` and `device_lists.left`.
        """
        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(alice_user_id, "correcthorse")
        room_id = self.helper.create_room_as(alice_user_id, tok=alice_access_token)

        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)
        next_batch = channel.json_body["next_batch"]

        compliant_user_id = "@john:remote"
        non_compliant_user_id = "@héllo:remote"

        for membership, device_lists_field in (
            (Membership.JOIN, "changed"),
            (Membership.LEAVE, "left"),
        ):
            for user_id in (compliant_user_id, non_compliant_user_id):
                self.get_success(
                    inject_member_event(self.hs, room_id, user_id, membership)
                )

            channel = self.make_request(
                "GET", f"/sync?since={next_batch}", access_token=alice_access_token
            )
            self.assertEqual(channel.code, 200, channel.json_body)
            next_batch = channel.json_body["next_batch"]

            device_lists = channel.json_body["device_lists"][device_lists_field]
            self.assertIn(compliant_user_id, device_lists)
            self.assertNotIn(non_compliant_user_id, device_lists)


class DeviceOneTimeKeysSyncTestCase(unittest.HomeserverTestCase):
    """
    Tests regarding device one time keys (`device_one_time_keys_count`) changes.

    Attributes:
        sync_endpoint: The endpoint under test to use for syncing.
        experimental_features: The experimental features homeserver config to use.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        sync.register_servlets,
        devices.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.e2e_keys_handler = hs.get_e2e_keys_handler()

    def test_no_device_one_time_keys(self) -> None:
        """
        Tests when no one time keys set, it still has the default `signed_curve25519` in
        `device_one_time_keys_count`
        """
        test_device_id = "TESTDEVICE"

        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        # Request an initial sync
        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check for those one time key counts
        self.assertDictEqual(
            channel.json_body["device_one_time_keys_count"],
            # Note that "signed_curve25519" is always returned in key count responses
            # regardless of whether we uploaded any keys for it. This is necessary until
            # https://github.com/matrix-org/matrix-doc/issues/3298 is fixed.
            {"signed_curve25519": 0},
            channel.json_body["device_one_time_keys_count"],
        )

    def test_returns_device_one_time_keys(self) -> None:
        """
        Tests that one time keys for the device/user are counted correctly in the `/sync`
        response
        """
        test_device_id = "TESTDEVICE"

        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        # Upload one time keys for the user/device
        keys: JsonDict = {
            "alg1:k1": "key1",
            "alg2:k2": {"key": "key2", "signatures": {"k1": "sig1"}},
            "alg2:k3": {"key": "key3"},
        }
        res = self.get_success(
            self.e2e_keys_handler.upload_keys_for_user(
                alice_user_id, test_device_id, {"one_time_keys": keys}
            )
        )
        # Note that "signed_curve25519" is always returned in key count responses
        # regardless of whether we uploaded any keys for it. This is necessary until
        # https://github.com/matrix-org/matrix-doc/issues/3298 is fixed.
        self.assertDictEqual(
            res,
            {"one_time_key_counts": {"alg1": 1, "alg2": 2, "signed_curve25519": 0}},
        )

        # Request an initial sync
        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check for those one time key counts
        self.assertDictEqual(
            channel.json_body["device_one_time_keys_count"],
            {"alg1": 1, "alg2": 2, "signed_curve25519": 0},
            channel.json_body["device_one_time_keys_count"],
        )


class DeviceUnusedFallbackKeySyncTestCase(unittest.HomeserverTestCase):
    """
    Tests regarding device one time keys (`device_unused_fallback_key_types`) changes.

    Attributes:
        sync_endpoint: The endpoint under test to use for syncing.
        experimental_features: The experimental features homeserver config to use.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        sync.register_servlets,
        devices.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = self.hs.get_datastores().main
        self.e2e_keys_handler = hs.get_e2e_keys_handler()

    def test_no_device_unused_fallback_key(self) -> None:
        """
        Test when no unused fallback key is set, it just returns an empty list. The MSC
        says "The device_unused_fallback_key_types parameter must be present if the
        server supports fallback keys.",
        https://github.com/matrix-org/matrix-spec-proposals/blob/54255851f642f84a4f1aaf7bc063eebe3d76752b/proposals/2732-olm-fallback-keys.md
        """
        test_device_id = "TESTDEVICE"

        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        # Request an initial sync
        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check for those one time key counts
        self.assertListEqual(
            channel.json_body["device_unused_fallback_key_types"],
            [],
            channel.json_body["device_unused_fallback_key_types"],
        )

    def test_returns_device_one_time_keys(self) -> None:
        """
        Tests that device unused fallback key type is returned correctly in the `/sync`
        """
        test_device_id = "TESTDEVICE"

        alice_user_id = self.register_user("alice", "correcthorse")
        alice_access_token = self.login(
            alice_user_id, "correcthorse", device_id=test_device_id
        )

        # We shouldn't have any unused fallback keys yet
        res = self.get_success(
            self.store.get_e2e_unused_fallback_key_types(alice_user_id, test_device_id)
        )
        self.assertEqual(res, [])

        # Upload a fallback key for the user/device
        self.get_success(
            self.e2e_keys_handler.upload_keys_for_user(
                alice_user_id,
                test_device_id,
                {"fallback_keys": {"alg1:k1": "fallback_key1"}},
            )
        )
        # We should now have an unused alg1 key
        fallback_res = self.get_success(
            self.store.get_e2e_unused_fallback_key_types(alice_user_id, test_device_id)
        )
        self.assertEqual(fallback_res, ["alg1"], fallback_res)

        # Request an initial sync
        channel = self.make_request("GET", "/sync", access_token=alice_access_token)
        self.assertEqual(channel.code, 200, channel.json_body)

        # Check for the unused fallback key types
        self.assertListEqual(
            channel.json_body["device_unused_fallback_key_types"],
            ["alg1"],
            channel.json_body["device_unused_fallback_key_types"],
        )


class ExcludeRoomTestCase(unittest.HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        sync.register_servlets,
        room.register_servlets,
    ]

    def prepare(
        self, reactor: MemoryReactor, clock: Clock, homeserver: HomeServer
    ) -> None:
        self.user_id = self.register_user("user", "password")
        self.tok = self.login("user", "password")

        self.excluded_room_id = self.helper.create_room_as(self.user_id, tok=self.tok)
        self.included_room_id = self.helper.create_room_as(self.user_id, tok=self.tok)

        # We need to manually append the room ID, because we can't know the ID before
        # creating the room, and we can't set the config after starting the homeserver.
        self.hs.get_sync_handler().rooms_to_exclude_globally.append(
            self.excluded_room_id
        )

    def test_join_leave(self) -> None:
        """Tests that rooms are correctly excluded from the 'join' and 'leave' sections of
        sync responses.
        """
        channel = self.make_request("GET", "/sync", access_token=self.tok)
        self.assertEqual(channel.code, 200, channel.result)

        self.assertNotIn(self.excluded_room_id, channel.json_body["rooms"]["join"])
        self.assertIn(self.included_room_id, channel.json_body["rooms"]["join"])

        self.helper.leave(self.excluded_room_id, self.user_id, tok=self.tok)
        self.helper.leave(self.included_room_id, self.user_id, tok=self.tok)

        channel = self.make_request(
            "GET",
            "/sync?since=" + channel.json_body["next_batch"],
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.result)

        self.assertNotIn(self.excluded_room_id, channel.json_body["rooms"]["leave"])
        self.assertIn(self.included_room_id, channel.json_body["rooms"]["leave"])

    def test_invite(self) -> None:
        """Tests that rooms are correctly excluded from the 'invite' section of sync
        responses.
        """
        invitee = self.register_user("invitee", "password")
        invitee_tok = self.login("invitee", "password")

        self.helper.invite(self.excluded_room_id, self.user_id, invitee, tok=self.tok)
        self.helper.invite(self.included_room_id, self.user_id, invitee, tok=self.tok)

        channel = self.make_request("GET", "/sync", access_token=invitee_tok)
        self.assertEqual(channel.code, 200, channel.result)

        self.assertNotIn(self.excluded_room_id, channel.json_body["rooms"]["invite"])
        self.assertIn(self.included_room_id, channel.json_body["rooms"]["invite"])

    def test_incremental_sync(self) -> None:
        """Tests that activity in the room is properly filtered out of incremental
        syncs.
        """
        channel = self.make_request("GET", "/sync", access_token=self.tok)
        self.assertEqual(channel.code, 200, channel.result)
        next_batch = channel.json_body["next_batch"]

        self.helper.send(self.excluded_room_id, tok=self.tok)
        self.helper.send(self.included_room_id, tok=self.tok)

        channel = self.make_request(
            "GET",
            f"/sync?since={next_batch}",
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.result)

        self.assertNotIn(self.excluded_room_id, channel.json_body["rooms"]["join"])
        self.assertIn(self.included_room_id, channel.json_body["rooms"]["join"])


class SyncCancellationTestCase(unittest.HomeserverTestCase):
    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        sync.register_servlets,
        room.register_servlets,
    ]

    def test_initial_sync(self) -> None:
        """Tests that an initial sync request can be cancelled."""
        user_id = self.register_user("user", "password")
        tok = self.login("user", "password")

        # Populate the account with a few rooms
        for _ in range(5):
            room_id = self.helper.create_room_as(user_id, tok=tok)
            self.helper.send(room_id, tok=tok)

        channel = make_request_with_cancellation_test(
            "test_initial_sync",
            self.reactor,
            self.site,
            "GET",
            "/_matrix/client/v3/sync",
            token=tok,
        )

        self.assertEqual(200, channel.code, msg=channel.result["body"])

    def test_incremental_sync(self) -> None:
        """Tests that an incremental sync request can be cancelled."""
        user_id = self.register_user("user", "password")
        tok = self.login("user", "password")

        # Populate the account with a few rooms
        room_ids = []
        for _ in range(5):
            room_id = self.helper.create_room_as(user_id, tok=tok)
            self.helper.send(room_id, tok=tok)
            room_ids.append(room_id)

        # Do an initial sync to get a since token.
        channel = self.make_request("GET", "/sync", access_token=tok)
        self.assertEqual(200, channel.code, msg=channel.result)
        since = channel.json_body["next_batch"]

        # Send some more messages to generate activity in the rooms.
        for room_id in room_ids:
            self.helper.send(room_id, tok=tok)

        channel = make_request_with_cancellation_test(
            "test_incremental_sync",
            self.reactor,
            self.site,
            "GET",
            f"/_matrix/client/v3/sync?since={since}&timeout=10000",
            token=tok,
        )

        self.assertEqual(200, channel.code, msg=channel.result["body"])


class SyncStateAfterTimelineStateTestCase(unittest.HomeserverTestCase):
    """Tests for the MSC4222 invariant that any state event served in a sync
    response's *timeline* is reflected in `state_after` (unless it lost state
    resolution): `state at since` + `state_after` must equal the state at the
    end of the timeline. See
    https://github.com/matrix-org/matrix-spec-proposals/pull/4222.

    This breaks when the `since` token falls inside a persist batch: the
    `current_state_delta_stream` row for a state event persisted in a batch is
    stamped with the *minimum* stream ordering of the batch, so such a token
    selects the event for the timeline but not its delta. A worker reading the
    events stream from replication routinely observes such a token, which is
    why this is seen on worker deployments and not on a single process.

    `test_state_after_with_token_inside_persist_batch` reproduces this end to
    end with a hand-built `since` token. Its preconditions -- the batch-minimum
    stamp, and that the events replication stream really hands out a token
    inside a batch -- are pinned in `tests/storage/test_state_deltas.py` and
    `tests/replication/tcp/streams/test_events.py`.

    The remaining tests guard that whatever repairs this reports the *resolved*
    state at the end of the timeline rather than replaying the timeline.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main

        self.alice = self.register_user("alice", "password")
        self.alice_tok = self.login("alice", "password")
        self.bob = self.register_user("bob", "password")
        self.bob_tok = self.login("bob", "password")

        # Named room, so that hero calculation doesn't inject current
        # membership state into the response and confuse the assertions.
        self.room_id = self.helper.create_room_as(
            self.alice, tok=self.alice_tok, extra_content={"name": "test room"}
        )
        self.helper.join(self.room_id, self.bob, tok=self.bob_tok)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _sync_url(self, lazy_load_members: bool, timeline_limit: int = 10) -> str:
        # The default `timeline_limit` of 10 is arbitrary: comfortably more
        # events than any test here produces between syncs, so the timeline is
        # never truncated unless a test passes a smaller limit on purpose.
        sync_filter: JsonDict = {"room": {"timeline": {"limit": timeline_limit}}}
        if lazy_load_members:
            sync_filter["room"]["state"] = {"lazy_load_members": True}
        return f"/sync?filter={json.dumps(sync_filter)}&use_state_after=true"

    def _sync(self, sync_url: str, since: str | None = None) -> JsonDict:
        url = sync_url if since is None else f"{sync_url}&since={since}"
        channel = self.make_request("GET", url, access_token=self.alice_tok)
        self.assertEqual(channel.code, 200, channel.result)
        return channel.json_body

    def _joined_room(self, response: JsonDict) -> JsonDict:
        rooms = response["rooms"].get("join", {})
        self.assertIn(self.room_id, rooms, f"room missing from sync: {response}")
        return rooms[self.room_id]

    def _timeline_ids(self, room: JsonDict) -> list[str]:
        return [e["event_id"] for e in room["timeline"]["events"]]

    def _state_after_ids(self, room: JsonDict) -> list[str]:
        return [e["event_id"] for e in room["state_after"]["events"]]

    def _persist_batch(self) -> tuple[EventBase, EventBase]:
        return self.get_success(
            persist_message_and_state_event_in_one_batch(
                self.hs, self.room_id, self.alice
            )
        )

    def _assert_state_after_is_current_state(self, room: JsonDict) -> None:
        """For a joined room `end_token` is the global `now_token`, so every
        entry in `state_after` must be the room's current state for that key.

        This is the guard against "fix" shapes that seed `state_after` straight
        from the timeline: a state event can be in the timeline and *not* be the
        state at the end of it.
        """
        current_state = self.get_success(
            self.store.get_partial_current_state_ids(self.room_id)
        )
        current_ids = set(current_state.values())
        for event in room["state_after"]["events"]:
            self.assertIn(
                event["event_id"],
                current_ids,
                f"state_after reports {event['type']}/{event['state_key']} = "
                f"{event['event_id']}, which is not the current state "
                f"({current_state.get((event['type'], event['state_key']))})",
            )

    # ------------------------------------------------------------------
    # The persist-batch window
    # ------------------------------------------------------------------

    def test_state_after_with_token_inside_persist_batch(self) -> None:
        """The end-to-end symptom of the batch-minimum stamp: if a client's
        `since` token lands strictly inside a persist batch (which a *reader*
        worker can
        observe, because it advances its events-stream position from replication
        RDATA batches that may split a persist batch), the state event is in the
        timeline of the next sync and must also be in `state_after`.
        """
        sync_url = self._sync_url(lazy_load_members=False)
        base = self._sync(sync_url)["next_batch"]
        base_token = self.get_success(StreamToken.from_string(self.store, base))

        message, state_event = self._persist_batch()
        message_pos = message.internal_metadata.stream_ordering
        assert message_pos is not None

        # A token positioned just after the message but before the state event
        # -- i.e. in the middle of the persist batch.
        split_token = base_token.copy_and_replace(
            StreamKeyType.ROOM, RoomStreamToken(stream=message_pos)
        )

        deltas_up_to_split = self.get_success(
            self.store.get_current_state_deltas_for_room(
                self.room_id,
                from_token=base_token.room_key,
                to_token=RoomStreamToken(stream=message_pos),
            )
        )
        self.assertIn(
            state_event.event_id,
            [d.event_id for d in deltas_up_to_split],
            "expected the delta to be visible *before* its event",
        )

        split_since = self.get_success(split_token.to_string(self.store))
        room = self._joined_room(self._sync(sync_url, split_since))
        self.assertIn(state_event.event_id, self._timeline_ids(room))
        self.assertIn(
            state_event.event_id,
            self._state_after_ids(room),
            f"state event in timeline but missing from state_after when the "
            f"since token splits a persist batch: {room}",
        )

    # ------------------------------------------------------------------
    # Guards: `state_after` must be the *resolved* state, not a replay of
    # the timeline
    # ------------------------------------------------------------------

    def test_state_res_loser_alone_in_timeline(self) -> None:
        """A state event that appears in the timeline but *loses* state
        resolution must not be reported in `state_after` -- `state_after` is
        the resolved state at the end of the timeline, not a replay of the
        timeline.

        Here the client has already synced past the first of two conflicting
        events, so the second one arrives alone in the timeline with no delta of
        its own.
        """
        sync_url = self._sync_url(lazy_load_members=False)

        fork_point = self.get_success(self.store.get_prev_events_for_room(self.room_id))

        # Pin the state resolution outcome: conflicted events at the same
        # mainline position are applied in `(origin_server_ts, event_id)`
        # order with the last application winning, so giving the first event
        # the later timestamp makes it deterministically beat the second one.
        now = self.clock.time_msec()

        first = self.get_success(
            inject_event(
                self.hs,
                room_id=self.room_id,
                type="m.call.member",
                state_key=self.alice,
                sender=self.alice,
                content={"memberships": [{"device_id": "FIRST"}]},
                prev_event_ids=fork_point,
                origin_server_ts=now + 1000,
            )
        )

        # The client syncs past the first event.
        since = self._sync(sync_url)["next_batch"]

        # A conflicting event forked off the same point arrives afterwards.
        second = self.get_success(
            inject_event(
                self.hs,
                room_id=self.room_id,
                type="m.call.member",
                state_key=self.alice,
                sender=self.alice,
                content={"memberships": [{"device_id": "SECOND"}]},
                prev_event_ids=fork_point,
                origin_server_ts=now,
            )
        )

        current_state = self.get_success(
            self.store.get_partial_current_state_ids(self.room_id)
        )
        self.assertEqual(
            current_state[("m.call.member", self.alice)],
            first.event_id,
            "test setup: expected the first event to win state resolution",
        )

        room = self._joined_room(self._sync(sync_url, since))
        self.assertIn(second.event_id, self._timeline_ids(room))
        self._assert_state_after_is_current_state(room)
        self.assertNotIn(
            second.event_id,
            self._state_after_ids(room),
            "a state-res loser leaked into state_after",
        )

    def test_state_after_is_current_state_with_split_token(self) -> None:
        """Whatever mechanism repairs the persist-batch window must not report
        anything other than the state at the end of the timeline."""
        sync_url = self._sync_url(lazy_load_members=False)
        base = self._sync(sync_url)["next_batch"]
        base_token = self.get_success(StreamToken.from_string(self.store, base))

        message, state_event = self._persist_batch()
        message_pos = message.internal_metadata.stream_ordering
        assert message_pos is not None

        split_token = base_token.copy_and_replace(
            StreamKeyType.ROOM, RoomStreamToken(stream=message_pos)
        )
        since = self.get_success(split_token.to_string(self.store))

        room = self._joined_room(self._sync(sync_url, since))
        self._assert_state_after_is_current_state(room)
        self.assertIn(state_event.event_id, self._state_after_ids(room))

    def test_gappy_timeline_with_split_token(self) -> None:
        """The gappy variant of the persist-batch window: the `since` token
        splits a persist batch *and* the timeline is truncated so that the
        state event falls outside the window. The state event is then in
        neither the timeline nor the deltas, but it is a state change since
        `since`, so `state_after` must still report it -- with `limited: true`
        the client relies entirely on `state_after` to bridge the gap.
        """
        sync_url = self._sync_url(lazy_load_members=False, timeline_limit=3)
        base = self._sync(sync_url)["next_batch"]
        base_token = self.get_success(StreamToken.from_string(self.store, base))

        message, state_event = self._persist_batch()
        message_pos = message.internal_metadata.stream_ordering
        assert message_pos is not None

        # Push the state event out of the timeline window: more fillers than
        # the timeline limit of 3, so the window holds fillers only.
        for i in range(10):
            self.helper.send(self.room_id, body=f"filler {i}", tok=self.bob_tok)

        split_token = base_token.copy_and_replace(
            StreamKeyType.ROOM, RoomStreamToken(stream=message_pos)
        )
        since = self.get_success(split_token.to_string(self.store))

        room = self._joined_room(self._sync(sync_url, since))
        self.assertTrue(room["timeline"].get("limited"), room)
        self.assertNotIn(state_event.event_id, self._timeline_ids(room))
        self.assertIn(
            state_event.event_id,
            self._state_after_ids(room),
            f"state event outside a truncated timeline is missing from "
            f"state_after when the since token splits a persist batch: {room}",
        )


class SyncStateAfterArchivedRoomTestCase(unittest.HomeserverTestCase):
    """Tests MSC4222 `state_after` behaviour for rooms the syncing user has
    left (i.e. rooms in the `leave` section of the sync response)."""

    servlets = [
        synapse.rest.admin.register_servlets,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def test_archived_room_state_after_not_newer_than_leave(self) -> None:
        """`state_after` for a left room must be the state at the end of that
        room's timeline, i.e. at the user's leave point — never state from
        after the leave.

        Scenario: with lazy-loading of members and `use_state_after` enabled,
        Alice does an incremental sync covering the window in which Bob sent a
        message and Alice then left. Bob changed his per-room displayname
        *after* Alice's leave; that post-leave membership event must NOT
        appear in Alice's `state_after` for the left room.
        """
        alice = self.register_user("alice", "password")
        alice_tok = self.login("alice", "password")
        bob = self.register_user("bob", "password")
        bob_tok = self.login("bob", "password")

        # Name the room to avoid heroes: those come from the *current*
        # summary — a separate leak path from the one under test.
        room_id = self.helper.create_room_as(
            alice, tok=alice_tok, extra_content={"name": "Some room name"}
        )
        self.helper.join(room_id, bob, tok=bob_tok)

        # Bob's membership as it will stand at Alice's leave point.
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v3/rooms/{room_id}/state/m.room.member/{bob}?format=event",
            access_token=alice_tok,
        )
        self.assertEqual(channel.code, 200, channel.result)
        bob_member_event_id_at_leave = channel.json_body["event_id"]

        # Lazy-load members; `include_redundant_members` bypasses the members
        # cache so Bob's membership appears in the incremental sync below.
        sync_filter = json.dumps(
            {
                "room": {
                    "state": {
                        "lazy_load_members": True,
                        "include_redundant_members": True,
                    },
                }
            }
        )
        sync_url = f"/sync?filter={sync_filter}&use_state_after=true"

        # Initial sync.
        channel = self.make_request("GET", sync_url, access_token=alice_tok)
        self.assertEqual(channel.code, 200, channel.result)
        since = channel.json_body["next_batch"]

        # Bob becomes a timeline sender in the next sync window.
        self.helper.send(room_id, body="hello", tok=bob_tok)

        # Alice leaves the room.
        self.helper.leave(room_id, alice, tok=alice_tok)

        # Bob's membership changes AFTER Alice's leave.
        post_leave_member_event = self.helper.send_state(
            room_id,
            EventTypes.Member,
            {"membership": "join", "displayname": "bob-post-leave"},
            tok=bob_tok,
            state_key=bob,
        )
        post_leave_member_event_id = post_leave_member_event["event_id"]

        # Incremental sync: the room is in the `leave` section.
        channel = self.make_request(
            "GET", f"{sync_url}&since={since}", access_token=alice_tok
        )
        self.assertEqual(channel.code, 200, channel.result)

        left_room = channel.json_body["rooms"]["leave"][room_id]
        state_after_events = left_room["state_after"]["events"]

        # Post-leave state must not appear in `state_after`.
        self.assertNotIn(
            post_leave_member_event_id,
            [e["event_id"] for e in state_after_events],
            f"state_after contains state from after the user's leave: "
            f"{state_after_events}",
        )

        # Bob's membership must be the one at the leave point.
        self.assertEqual(
            [
                e["event_id"]
                for e in state_after_events
                if e["type"] == EventTypes.Member and e["state_key"] == bob
            ],
            [bob_member_event_id_at_leave],
        )


class SyncLazyLoadedMembersCacheTestCase(unittest.HomeserverTestCase):
    """Tests for the per-device cache of lazy-loaded members already sent.

    A membership left out of a response as already sent is lost for good if
    the client never processed the response that carried it. The cache must
    only trust a response once the client has synced from its `next_batch`.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.alice = self.register_user("alice", "password")
        self.alice_device = "alice_device"
        self.alice_tok = self.login("alice", "password", device_id=self.alice_device)
        self.bob = self.register_user("bob", "password")
        self.bob_tok = self.login("bob", "password")

        # Named room, so that hero calculation doesn't inject current
        # membership state into the response and confuse the assertions.
        self.room_id = self.helper.create_room_as(
            self.alice, tok=self.alice_tok, extra_content={"name": "test room"}
        )
        self.helper.join(self.room_id, self.bob, tok=self.bob_tok)

        # Push bob's join out of the initial sync's timeline, so that his
        # membership has not been sent to the client when a test starts.
        for i in range(10):
            self.helper.send(self.room_id, body=f"pad {i}", tok=self.alice_tok)

    def _sync_request(
        self,
        use_state_after: bool,
        since: str | None = None,
        *,
        timeline_limit: int = 10,
        timeline_not_types: list[str] | None = None,
        timeout_ms: int = 0,
        await_result: bool = True,
    ) -> FakeChannel:
        """Make a lazy-loading `/sync` request as alice."""
        timeline_filter: JsonDict = {"limit": timeline_limit}
        if timeline_not_types is not None:
            timeline_filter["not_types"] = timeline_not_types
        sync_filter: JsonDict = {
            "room": {
                "timeline": timeline_filter,
                "state": {"lazy_load_members": True},
            }
        }
        url = f"/sync?filter={json.dumps(sync_filter)}&timeout={timeout_ms}"
        if use_state_after:
            url += "&use_state_after=true"
        if since is not None:
            url += f"&since={since}"
        return self.make_request(
            "GET", url, access_token=self.alice_tok, await_result=await_result
        )

    def _sync(
        self,
        use_state_after: bool,
        since: str | None = None,
        *,
        timeline_limit: int = 10,
        timeline_not_types: list[str] | None = None,
    ) -> JsonDict:
        """Sync as alice and return the response body."""
        channel = self._sync_request(
            use_state_after,
            since,
            timeline_limit=timeline_limit,
            timeline_not_types=timeline_not_types,
        )
        self.assertEqual(channel.code, 200, channel.result)
        return channel.json_body

    def _room(self, response: JsonDict) -> JsonDict:
        """Extract the room dict for the test room from a sync response."""
        rooms = response["rooms"].get("join", {})
        self.assertIn(self.room_id, rooms, f"room missing from sync: {response}")
        return rooms[self.room_id]

    def _timeline_ids(self, response: JsonDict) -> list[str]:
        return [e["event_id"] for e in self._room(response)["timeline"]["events"]]

    def _state_events(
        self, response: JsonDict, use_state_after: bool
    ) -> list[JsonDict]:
        """Extract the list of state events from the test room in a sync response."""
        key = "state_after" if use_state_after else "state"
        return self._room(response)[key]["events"]

    def _state_ids(self, response: JsonDict, use_state_after: bool) -> list[str]:
        """Extract the list of state event IDs from the test room in a sync
        response."""
        return [e["event_id"] for e in self._state_events(response, use_state_after)]

    def _members_in_state(self, response: JsonDict, use_state_after: bool) -> list[str]:
        """Extract the list of member state keys from the test room in a sync
        response."""
        return [
            e["state_key"]
            for e in self._state_events(response, use_state_after)
            if e["type"] == EventTypes.Member
        ]

    def _park_incremental_path(self) -> tuple[Deferred, list[str]]:
        """Make the next incremental room state computation wait on the
        returned Deferred. By then the request has entered
        `building_response`. The list receives the room ID of the parked
        computation."""
        handler = self.hs.get_sync_handler()
        original = handler._compute_state_delta_for_incremental_sync
        gate: "Deferred[None]" = Deferred()
        parked: list[str] = []

        async def wrapper(
            room_id: str, *args: object, **kwargs: object
        ) -> tuple[StateMap[str], set[StateKey]]:
            if not parked:
                parked.append(room_id)
                await gate
            return await original(room_id, *args, **kwargs)  # type: ignore[arg-type]

        handler._compute_state_delta_for_incremental_sync = wrapper  # type: ignore[method-assign]
        return gate, parked

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_member_sent_once_when_acknowledged(
        self, _: str, use_state_after: bool
    ) -> None:
        """A lazy-loaded member is sent the first time it is needed and left
        out once the client has synced past the response that carried it."""
        t0 = self._sync(use_state_after)["next_batch"]

        self.helper.send(self.room_id, body="one", tok=self.bob_tok)
        response = self._sync(use_state_after, t0)
        self.assertEqual(self._members_in_state(response, use_state_after), [self.bob])
        t1 = response["next_batch"]

        self.helper.send(self.room_id, body="two", tok=self.bob_tok)
        response = self._sync(use_state_after, t1)
        self.assertEqual(self._members_in_state(response, use_state_after), [])

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_member_not_resent_on_resync_from_token_that_carried_it(
        self, _: str, use_state_after: bool
    ) -> None:
        """A client that resumes from an older token is only sent again the
        members carried by the responses after that token.

        A member sent in the response that ended at the resumed-from token was
        processed by the client before it saved that token, so it must not be
        sent again. matrix-js-sdk saves its sync store every few minutes and
        resumes from the saved token on reload, so this is the common case.
        """
        t0 = self._sync(use_state_after)["next_batch"]

        # bob's membership is carried by the response that ends at `t1`.
        self.helper.send(self.room_id, body="one", tok=self.bob_tok)
        response = self._sync(use_state_after, t0)
        self.assertEqual(self._members_in_state(response, use_state_after), [self.bob])
        t1 = response["next_batch"]

        # The client processes further responses, then reloads from `t1`.
        self.helper.send(self.room_id, body="two", tok=self.bob_tok)
        self._sync(use_state_after, t1)
        self.helper.send(self.room_id, body="three", tok=self.bob_tok)
        response = self._sync(use_state_after, t1)
        self.assertEqual(
            self._members_in_state(response, use_state_after),
            [],
            f"bob's membership re-sent on resume from the token that carried "
            f"it: {response}",
        )

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_member_resent_on_retry_from_same_token(
        self, _: str, use_state_after: bool
    ) -> None:
        """A client that gives up on a slow request and retries it must get the
        lazy-loaded members again. It never processed the first response."""
        t0 = self._sync(use_state_after)["next_batch"]

        self.helper.send(self.room_id, body="hello", tok=self.bob_tok)
        for attempt in range(2):
            response = self._sync(use_state_after, t0)
            self.assertEqual(
                self._members_in_state(response, use_state_after),
                [self.bob],
                f"bob's membership missing on attempt {attempt}: {response}",
            )

    def test_membership_change_resent_on_resync_from_older_token(self) -> None:
        """A membership change must be in `state_after` every time the sync
        window covers it, even if it has been sent before.

        Clients do not persist every `since` token. matrix-js-sdk saves its
        sync store every few minutes, so after a reload it resumes from a token
        older than the one the change was first delivered on. A `state_after`
        client never applies state from the timeline, so if the change is left
        out of `state_after` it keeps the stale membership until it clears its
        cache. A kicked user stays shown as joined.
        """
        t0 = self._sync(use_state_after=True)["next_batch"]

        self.helper.send(self.room_id, body="hello", tok=self.bob_tok)
        t1 = self._sync(use_state_after=True, since=t0)["next_batch"]

        kick = self.helper.change_membership(
            self.room_id, self.alice, self.bob, "leave", tok=self.alice_tok
        )

        # The live client sees the kick.
        response = self._sync(use_state_after=True, since=t1)
        self.assertIn(kick["event_id"], self._state_ids(response, use_state_after=True))

        # The client reloads from the older persisted token.
        response = self._sync(use_state_after=True, since=t0)
        self.assertIn(kick["event_id"], self._timeline_ids(response))
        self.assertIn(
            kick["event_id"],
            self._state_ids(response, use_state_after=True),
            f"membership change missing from state_after on re-sync from an "
            f"older token: {response}",
        )

    def test_gappy_membership_change_resent_on_resync_from_older_token(
        self,
    ) -> None:
        """The same for `state`. A membership change that falls in the gap of
        a limited timeline is only conveyed by `state`, so it must be there
        every time the sync window covers it."""
        t0 = self._sync(use_state_after=False, timeline_limit=1)["next_batch"]

        self.helper.send(self.room_id, body="hello", tok=self.bob_tok)
        t1 = self._sync(use_state_after=False, since=t0, timeline_limit=1)["next_batch"]

        kick = self.helper.change_membership(
            self.room_id, self.alice, self.bob, "leave", tok=self.alice_tok
        )
        # A later message, so that the kick falls into the gap of the
        # one-event timeline.
        self.helper.send(self.room_id, body="after", tok=self.alice_tok)

        # The live client sees the kick in `state`.
        response = self._sync(use_state_after=False, since=t1, timeline_limit=1)
        self.assertTrue(self._room(response)["timeline"]["limited"])
        self.assertNotIn(kick["event_id"], self._timeline_ids(response))
        self.assertIn(
            kick["event_id"], self._state_ids(response, use_state_after=False)
        )

        # The client reloads from the older persisted token.
        response = self._sync(use_state_after=False, since=t0, timeline_limit=1)
        self.assertNotIn(kick["event_id"], self._timeline_ids(response))
        self.assertIn(
            kick["event_id"],
            self._state_ids(response, use_state_after=False),
            f"membership change missing from state on re-sync from an older "
            f"token: {response}",
        )

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_member_not_resent_after_empty_long_poll_wakeup(
        self, _: str, use_state_after: bool
    ) -> None:
        """A long-poll that wakes up with nothing to send keeps waiting. The
        response it eventually returns must still leave out the members the
        client already has.

        The notifier calls back into the sync handler on every wakeup within
        one request. An empty result is not a response the client lost.
        """
        not_types = ["m.spurious"]
        t0 = self._sync(use_state_after, timeline_not_types=not_types)["next_batch"]

        self.helper.send(self.room_id, body="one", tok=self.bob_tok)
        response = self._sync(use_state_after, t0, timeline_not_types=not_types)
        self.assertEqual(self._members_in_state(response, use_state_after), [self.bob])
        t1 = response["next_batch"]

        channel = self._sync_request(
            use_state_after,
            t1,
            timeline_not_types=not_types,
            timeout_ms=30000,
            await_result=False,
        )

        # Wakes the long-poll, but the filter drops the event, so the result is
        # empty and the notifier waits again.
        self.helper.send_event(
            self.room_id, type="m.spurious", content={}, tok=self.bob_tok
        )
        self.assertFalse(channel.is_finished())

        self.helper.send(self.room_id, body="two", tok=self.bob_tok)
        channel.await_result()
        self.assertEqual(channel.code, 200, channel.result)
        response = channel.json_body
        self.assertEqual(len(self._timeline_ids(response)), 1)
        self.assertEqual(self._members_in_state(response, use_state_after), [])

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_membership_change_sent_when_cache_claims_it_was(
        self, _: str, use_state_after: bool
    ) -> None:
        """A membership change since `since` is sent even when the cache says
        the client already has it.

        The cache only decides whether to leave out the memberships fetched for
        timeline senders. It can be wrong: a retry of a request can run while
        the original is still being built, and the original then marks members
        the retry has to send. A change must never depend on it.
        """
        t0 = self._sync(use_state_after, timeline_limit=1)["next_batch"]

        kick = self.helper.change_membership(
            self.room_id, self.alice, self.bob, "leave", tok=self.alice_tok
        )
        # A later message, so that the kick falls into the gap of the
        # one-event timeline and only `state` can carry it.
        self.helper.send(self.room_id, body="after the kick", tok=self.alice_tok)

        # Claim the kick was already sent in the response that ended at `t0`.
        # Syncing from `t0` does not forget this, as the client has acknowledged
        # that response.
        t0_token = self.get_success(
            StreamToken.from_string(self.hs.get_datastores().main, t0)
        )
        cache = self.hs.get_sync_handler().get_lazy_loaded_members_cache(
            (self.alice, self.alice_device)
        )
        cache.record(self.bob, kick["event_id"], t0_token.room_key)

        response = self._sync(use_state_after, t0, timeline_limit=1)
        self.assertNotIn(kick["event_id"], self._timeline_ids(response))
        self.assertIn(kick["event_id"], self._state_ids(response, use_state_after))

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_full_state_is_not_filtered_through_cache(
        self, _: str, use_state_after: bool
    ) -> None:
        """A newly joined room is sent its full (lazy-loaded) state, including
        the user's own membership, even if the cache claims that membership was
        already sent.

        This test should only be needed while there are gaps in the lazy-loaded
        membership cache logic. Specifically, around its handling of concurrent
        sync requests.
        """

        # Do a sync before joining a new room.
        t0 = self._sync(use_state_after)["next_batch"]

        room2 = self.helper.create_room_as(
            self.bob, tok=self.bob_tok, extra_content={"name": "room 2"}
        )
        self.helper.invite(room2, self.bob, self.alice, tok=self.bob_tok)
        join = self.helper.join(room2, self.alice, tok=self.alice_tok)

        # Push the join out of the 10 event timeline, so that only the state
        # section can carry alice's membership.
        for i in range(10):
            self.helper.send(room2, body=f"welcome {i}", tok=self.bob_tok)

        # Directly change the cache so that it thinks the join was already sent.
        t0_token = self.get_success(
            StreamToken.from_string(self.hs.get_datastores().main, t0)
        )
        cache = self.hs.get_sync_handler().get_lazy_loaded_members_cache(
            (self.alice, self.alice_device)
        )
        cache.record(self.alice, join["event_id"], t0_token.room_key)

        # Do a sync from t0, which will include the full state for the newly
        # joined room. Despite what the cache says, the full state should still
        # include the user's own membership.
        response = self._sync(use_state_after, t0)

        key = "state_after" if use_state_after else "state"
        members = [
            e["state_key"]
            for e in response["rooms"]["join"][room2][key]["events"]
            if e["type"] == EventTypes.Member
        ]
        self.assertIn(self.alice, members)

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_reload_overlapping_old_request(
        self, _: str, use_state_after: bool
    ) -> None:
        """An incremental sync from an older token, built while the request
        from before the reload is still running, must send the members the
        client has not received since that token
        (element-hq/element-web#35567).

        Element Web reloads from a token persisted minutes earlier, while the
        request from before the reload may still be building on the server.
        Entries recorded after the reload's token, before or during its build,
        are for responses the reloaded client never processed.
        """
        t0 = self._sync(use_state_after)["next_batch"]
        # bob's membership is sent and recorded in the response ending at
        # t_live, which the reload will not have processed.
        self.helper.send(self.room_id, body="pad", tok=self.bob_tok)
        t_live = self._sync(use_state_after, t0)["next_batch"]
        self.helper.send(self.room_id, body="hi", tok=self.bob_tok)

        gate, parked = self._park_incremental_path()
        reload = self._sync_request(use_state_after, t0, await_result=False)
        self.pump()
        self.assertEqual(parked, [self.room_id])

        # The request from before the reload is from t_live, whose response
        # carried bob's membership, so it leaves bob out.
        old = self._sync(use_state_after, t_live)
        self.assertEqual(self._members_in_state(old, use_state_after), [])

        gate.callback(None)
        reload.await_result()
        self.assertEqual(reload.code, 200, reload.result)
        self.assertEqual(
            self._members_in_state(reload.json_body, use_state_after), [self.bob]
        )

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_two_clients_on_one_device_do_not_trust_each_other(
        self, _: str, use_state_after: bool
    ) -> None:
        """Two clients sharing a device build responses one after another and
        end at the same position. What one of them was sent must not be left
        out for the other.

        Client X syncs from before charlie's join. Client Y starts with an
        initial sync whose timeline no longer holds the join, so Y has never
        seen charlie's membership. X's next response carries the join and
        ends at the same position Y's did. When charlie then sends a message,
        Y must still be sent his membership.
        """
        charlie = self.register_user("charlie", "password")
        charlie_tok = self.login("charlie", "password")

        x0 = self._sync(use_state_after)["next_batch"]

        self.helper.join(self.room_id, charlie, tok=charlie_tok)
        for i in range(10):
            self.helper.send(self.room_id, body=f"after join {i}", tok=self.alice_tok)

        y0 = self._sync(use_state_after)["next_batch"]
        x1 = self._sync(use_state_after, x0)["next_batch"]
        self.assertEqual(x1, y0)

        self.helper.send(self.room_id, body="hello", tok=charlie_tok)
        response = self._sync(use_state_after, y0)
        self.assertIn(charlie, self._members_in_state(response, use_state_after))

    @parameterized.expand([("state", False), ("state_after", True)])
    def test_initial_sync_after_other_client(
        self, _: str, use_state_after: bool
    ) -> None:
        """An initial sync that ends where another client of the device already
        is must not record what it sent. That client has not seen it.

        As in `test_two_clients_on_one_device_do_not_trust_each_other`, but
        the incremental sync comes first, so the initial sync is the response
        that must not record.
        """
        x0 = self._sync(use_state_after)["next_batch"]
        self.helper.send(self.room_id, body="b", tok=self.bob_tok)
        self.helper.send(self.room_id, body="a", tok=self.alice_tok)

        # Client X does an incremental sync that only gets alice's message,
        # not bob's.
        rx = self._sync(use_state_after, x0, timeline_limit=1)
        x1 = rx["next_batch"]
        self.assertNotIn(self.bob, self._members_in_state(rx, use_state_after))

        # Client Y does an initial sync that includes bob's message. It ends at
        # the same position as X's sync.
        ry = self._sync(use_state_after, timeline_limit=2)
        self.assertEqual(ry["next_batch"], x1)
        self.assertIn(self.bob, self._members_in_state(ry, use_state_after))

        # Client X does an incremental sync including a new message from bob,
        # and must get bob's membership.
        self.helper.send(self.room_id, body="c", tok=self.bob_tok)
        rx2 = self._sync(use_state_after, x1, timeline_limit=1)
        self.assertIn(self.bob, self._members_in_state(rx2, use_state_after))

    def test_cache_kept_while_device_keeps_syncing(self) -> None:
        """The cache's rules only hold within one cache object, so a device
        that keeps syncing must keep its object. Only a device idle for the
        cache's lifetime starts afresh."""
        handler = self.hs.get_sync_handler()
        key = (self.alice, self.alice_device)
        t0 = self._sync(use_state_after=False)["next_batch"]
        cache = handler.get_lazy_loaded_members_cache(key)

        # Two syncs, each within the lifetime but more than it apart in total.
        self.reactor.advance(20 * 60)
        t1 = self._sync(use_state_after=False, since=t0)["next_batch"]
        self.reactor.advance(20 * 60)
        self._sync(use_state_after=False, since=t1)
        self.assertIs(handler.get_lazy_loaded_members_cache(key), cache)

        # Idle for the whole lifetime: dropped.
        self.reactor.advance(31 * 60)
        self.assertIsNot(handler.get_lazy_loaded_members_cache(key), cache)


class ServerAnnouncementsSyncTestCase(unittest.HomeserverTestCase):
    """Tests that server announcement rooms are delivered to users who are not
    members of them, with a synthetic join for the syncing user.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
        account_data.register_servlets,
        tags.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.announcer = self.register_user("announcer", "pass")
        self.announcer_tok = self.login("announcer", "pass")
        self.former = self.register_user("former", "pass")
        self.former_tok = self.login("former", "pass")
        self.bob = self.register_user("bob", "pass")
        self.bob_tok = self.login("bob", "pass")

        self.config = hs.config.serverannouncements
        self.config.rooms = [
            ServerAnnouncementRoom(
                config_id="news",
                room_name="Server News",
                room_topic="News from the server",
                room_avatar_url=None,
                room_avatar_path=None,
                allowed_user_ids=[self.announcer, self.former],
            )
        ]
        self.handler = hs.get_server_announcements_handler()
        self.store = hs.get_datastores().main
        self.get_success(self.handler.reconcile_rooms())
        room_id = self.get_success(self.store.get_server_announcement_room("news"))
        assert room_id is not None
        self.room_id = room_id

    def _sync(
        self,
        tok: str,
        since: str | None = None,
        full_state: bool = False,
        filter: JsonDict | None = None,
        use_state_after: bool = False,
    ) -> JsonDict:
        params = []
        if since is not None:
            params.append(f"since={since}")
        if full_state:
            params.append("full_state=true")
        if use_state_after:
            params.append("use_state_after=true")
        if filter is not None:
            params.append(f"filter={json.dumps(filter)}")
        channel = self.make_request(
            "GET", "/sync?" + "&".join(params), access_token=tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return channel.json_body

    def _announce(self, body: str) -> str:
        return self.helper.send(self.room_id, body, tok=self.announcer_tok)["event_id"]

    def _assert_not_delivered(self, response: JsonDict) -> None:
        for section in ("join", "invite", "leave", "knock"):
            self.assertNotIn(
                self.room_id, response.get("rooms", {}).get(section, {}), section
            )

    def _assert_delivered(self, response: JsonDict, user_id: str) -> JsonDict:
        """Assert that the announcement room is in the `join` section with a
        synthetic join for `user_id` and no unread counts, and return it.
        """
        room = response["rooms"]["join"][self.room_id]
        state = room["state_after"] if "state_after" in room else room["state"]

        own_memberships = [
            event
            for event in state["events"] + room["timeline"]["events"]
            if event["type"] == EventTypes.Member and event["state_key"] == user_id
        ]
        self.assertEqual(len(own_memberships), 1, own_memberships)
        membership = own_memberships[0]
        self.assertTrue(
            membership["event_id"].startswith(SYNTHETIC_JOIN_EVENT_ID_PREFIX),
            membership,
        )
        self.assertEqual(membership["content"], {"membership": Membership.JOIN})
        create_event = self.get_success(
            self.store.get_create_event_for_room(self.room_id)
        )
        self.assertEqual(membership["origin_server_ts"], create_event.origin_server_ts)

        self.assertEqual(
            room["unread_notifications"],
            {"highlight_count": 0, "notification_count": 0},
        )
        return room

    def _timeline_ids(self, room: JsonDict) -> list[str]:
        return [event["event_id"] for event in room["timeline"]["events"]]

    def _timeline_types(self, room: JsonDict) -> list[str]:
        return [event["type"] for event in room["timeline"]["events"]]

    def _state_types(self, room: JsonDict) -> set[str]:
        return {event["type"] for event in room["state"]["events"]}

    def test_incremental_sync_delivers_new_announcement(self) -> None:
        """A non-member syncing incrementally gets an announcement sent since
        their token, with the room's full state.
        """
        since = self._sync(self.bob_tok)["next_batch"]
        event_id = self._announce("hello")

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [event_id])
        self.assertTrue(
            {EventTypes.Create, EventTypes.Name, EventTypes.Topic}
            <= self._state_types(room)
        )

    def test_incremental_sync_without_new_announcement(self) -> None:
        """An announcement room with nothing new since the token is left out of
        an incremental sync.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]

        self._assert_not_delivered(self._sync(self.bob_tok, since))

    def test_incremental_sync_after_first_announcement(self) -> None:
        """A non-member who has synced past an announcement room's first
        announcement gets a later announcement with only the synthetic join in
        `state`, as nothing else changed since their token.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]
        event_id = self._announce("again")

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [event_id])
        self.assertEqual(
            [event["type"] for event in room["state"]["events"]], [EventTypes.Member]
        )

    def test_members_get_their_real_membership(self) -> None:
        """Members of an announcement room sync it as a regular room."""
        self._announce("hello")

        room = self._sync(self.announcer_tok)["rooms"]["join"][self.room_id]
        memberships = [
            event
            for event in room["state"]["events"] + room["timeline"]["events"]
            if event["type"] == EventTypes.Member
        ]
        self.assertIn(self.announcer, {event["state_key"] for event in memberships})
        for event in memberships:
            self.assertFalse(
                event["event_id"].startswith(SYNTHETIC_JOIN_EVENT_ID_PREFIX), event
            )

    def test_full_state_sync_delivers_earlier_announcement(self) -> None:
        """An incremental sync with `full_state` delivers the state of an
        announcement room even when there is no announcement since the token.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]

        room = self._assert_delivered(
            self._sync(self.bob_tok, since, full_state=True), self.bob
        )
        self.assertEqual(self._timeline_ids(room), [])
        self.assertTrue(
            {EventTypes.Create, EventTypes.Name, EventTypes.Topic}
            <= self._state_types(room)
        )

    def test_full_state_sync_without_announcement(self) -> None:
        """An announcement room without any announcement is left out of an
        incremental sync with `full_state`.
        """
        since = self._sync(self.bob_tok)["next_batch"]

        self._assert_not_delivered(self._sync(self.bob_tok, since, full_state=True))

    def test_initial_sync_delivers_announcements(self) -> None:
        """An initial sync delivers an announcement room with its most recent
        announcements.
        """
        event_ids = [self._announce(f"message {i}") for i in range(3)]

        room = self._assert_delivered(
            self._sync(self.bob_tok, filter={"room": {"timeline": {"limit": 2}}}),
            self.bob,
        )
        self.assertEqual(self._timeline_ids(room), event_ids[-2:])
        self.assertTrue(room["timeline"]["limited"])

    def test_state_changes_after_last_announcement(self) -> None:
        """An announcement room is delivered on initial, incremental and
        `full_state` syncs even when state changes push its last announcement
        out of the timeline. The incremental sync has the state changes in its
        timeline.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]

        self.config.rooms = [
            attr.evolve(
                self.config.rooms[0], room_name="New name", room_topic="New topic"
            )
        ]
        self.get_success(self.handler.reconcile_rooms())
        filter = {"room": {"timeline": {"limit": 1}}}

        for response in (
            self._sync(self.bob_tok, filter=filter),
            self._sync(self.bob_tok, since, filter=filter),
            self._sync(self.bob_tok, since, full_state=True, filter=filter),
        ):
            room = self._assert_delivered(response, self.bob)
            self.assertNotIn(EventTypes.Message, self._timeline_types(room))
            topic = [
                event
                for event in room["state"]["events"] + room["timeline"]["events"]
                if event["type"] == EventTypes.Topic
            ][-1]
            self.assertEqual(topic["content"]["topic"], "New topic")

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertIn(EventTypes.Topic, self._timeline_types(room))

    def test_state_change_after_announcement(self) -> None:
        """Once an announcement room has had an announcement, a state change
        such as a sender leaving delivers the room to non-members with the
        change in the timeline, as it does for members.
        """
        self._announce("hello")
        bob_since = self._sync(self.bob_tok)["next_batch"]
        announcer_since = self._sync(self.announcer_tok)["next_batch"]

        leave_id = self.helper.leave(self.room_id, self.former, tok=self.former_tok)[
            "event_id"
        ]

        room = self._assert_delivered(self._sync(self.bob_tok, bob_since), self.bob)
        self.assertEqual(self._timeline_ids(room), [leave_id])
        room = self._sync(self.announcer_tok, announcer_since)["rooms"]["join"][
            self.room_id
        ]
        self.assertEqual(self._timeline_ids(room), [leave_id])

    def test_state_change_before_first_announcement(self) -> None:
        """Before an announcement room's first announcement, a state change such
        as a sender leaving does not deliver the room on incremental sync.
        """
        since = self._sync(self.bob_tok)["next_batch"]

        self.helper.leave(self.room_id, self.former, tok=self.former_tok)

        self._assert_not_delivered(self._sync(self.bob_tok, since))

    def test_initial_sync_without_announcement(self) -> None:
        """An announcement room without any announcement is left out of an
        initial sync.
        """
        self._assert_not_delivered(self._sync(self.bob_tok))

    def test_filtered_out_room(self) -> None:
        """An announcement room excluded by the sync filter is not delivered."""
        self._announce("hello")
        filter = {"room": {"not_rooms": [self.room_id]}}

        since = self._sync(self.bob_tok, filter=filter)["next_batch"]
        self._announce("again")

        self._assert_not_delivered(self._sync(self.bob_tok, filter=filter))
        self._assert_not_delivered(self._sync(self.bob_tok, since, filter=filter))
        self._assert_not_delivered(
            self._sync(self.bob_tok, since, full_state=True, filter=filter)
        )

    def test_excluded_user(self) -> None:
        """A user in `excluded_user_ids` is not delivered the room, while other
        non-members still are.
        """
        carol = self.register_user("carol", "pass")
        carol_tok = self.login("carol", "pass")
        self.config.rooms = [
            attr.evolve(self.config.rooms[0], excluded_user_ids=[self.bob])
        ]
        self._announce("hello")

        since = self._sync(self.bob_tok)["next_batch"]
        self._announce("again")

        self._assert_not_delivered(self._sync(self.bob_tok))
        self._assert_not_delivered(self._sync(self.bob_tok, since))
        self._assert_not_delivered(self._sync(self.bob_tok, since, full_state=True))
        self._assert_delivered(self._sync(carol_tok), carol)

    def test_excluded_former_member(self) -> None:
        """A member removed from the room by the config and excluded from it
        gets their real leave instead of the synthetic join.
        """
        since = self._sync(self.former_tok)["next_batch"]

        self.config.rooms = [
            attr.evolve(
                self.config.rooms[0],
                allowed_user_ids=[self.announcer],
                excluded_user_ids=[self.former],
            )
        ]
        self.get_success(self.handler.reconcile_rooms())
        self._announce("hello")

        for response in (
            self._sync(self.former_tok, since),
            self._sync(self.former_tok),
        ):
            self.assertNotIn(self.room_id, response["rooms"].get("join", {}))
            self.assertIn(self.room_id, response["rooms"]["leave"])

    def test_removed_member(self) -> None:
        """A member removed from the room by the config switches straight to the
        synthetic join and the room's current power levels, then gets later
        announcements as a non-member, on initial sync too.
        """
        since = self._sync(self.former_tok)["next_batch"]

        self.config.rooms = [
            attr.evolve(self.config.rooms[0], allowed_user_ids=[self.announcer])
        ]
        self.get_success(self.handler.reconcile_rooms())
        response = self._sync(self.former_tok, since)
        room = self._assert_delivered(response, self.former)
        self.assertNotIn(EventTypes.Message, self._timeline_types(room))
        power_levels = [
            event
            for event in room["state"]["events"] + room["timeline"]["events"]
            if event["type"] == EventTypes.PowerLevels
        ][-1]
        self.assertNotIn(self.former, power_levels["content"]["users"])

        event_id = self._announce("hello")
        room = self._assert_delivered(
            self._sync(self.former_tok, response["next_batch"]), self.former
        )
        self.assertEqual(self._timeline_ids(room), [event_id])

        room = self._assert_delivered(self._sync(self.former_tok), self.former)
        self.assertEqual(self._timeline_ids(room)[-1], event_id)

    def test_removed_member_syncing_after_announcements(self) -> None:
        """A member removed from the room by the config while offline gets the
        announcements sent since their removal on their next incremental sync.
        """
        since = self._sync(self.former_tok)["next_batch"]

        self.config.rooms = [
            attr.evolve(self.config.rooms[0], allowed_user_ids=[self.announcer])
        ]
        self.get_success(self.handler.reconcile_rooms())
        event_ids = [self._announce(f"message {i}") for i in range(2)]

        response = self._sync(self.former_tok, since)
        self.assertNotIn(self.room_id, response["rooms"].get("leave", {}))
        room = self._assert_delivered(response, self.former)
        self.assertEqual(self._timeline_ids(room)[-2:], event_ids)

    def test_member_leaving(self) -> None:
        """A member who leaves the room on their own switches straight to the
        synthetic join, even when no announcement is sent.
        """
        since = self._sync(self.former_tok)["next_batch"]

        self.helper.leave(self.room_id, self.former, tok=self.former_tok)

        room = self._assert_delivered(self._sync(self.former_tok, since), self.former)
        self.assertEqual(self._timeline_ids(room), [])

    def test_initial_sync_after_leaving(self) -> None:
        """A former member who left on their own gets a single, synthetic join
        on initial sync, even when their real leave is among the recent events.
        """
        self.helper.leave(self.room_id, self.former, tok=self.former_tok)
        self._announce("hello")

        self._assert_delivered(self._sync(self.former_tok), self.former)

    def test_no_device_list_changes(self) -> None:
        """Delivering an announcement room does not report its members as users
        whose device lists changed.
        """
        since = self._sync(self.bob_tok)["next_batch"]
        self._announce("hello")

        response = self._sync(self.bob_tok, since)
        self._assert_delivered(response, self.bob)
        self.assertEqual(response.get("device_lists", {}).get("changed", []), [])

    def test_marked_unread_without_new_events(self) -> None:
        """A non-member who marks an announcement room as unread gets
        `m.marked_unread` on their next incremental sync, even when nothing
        else happened in the room.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]

        channel = self.make_request(
            "PUT",
            f"/user/{self.bob}/rooms/{self.room_id}/account_data/m.marked_unread",
            {"unread": True},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [])
        self.assertEqual(
            room["account_data"]["events"],
            [
                {"type": "m.tag", "content": {"tags": {"m.server_notice": {}}}},
                {"type": "m.marked_unread", "content": {"unread": True}},
            ],
        )

    def test_marked_unread_with_new_announcement(self) -> None:
        """A non-member who marks an announcement room as unread, followed by a
        new announcement, gets both the announcement and `m.marked_unread` in
        the room on their next incremental sync.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]

        channel = self.make_request(
            "PUT",
            f"/user/{self.bob}/rooms/{self.room_id}/account_data/m.marked_unread",
            {"unread": True},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        event_id = self._announce("again")

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [event_id])
        self.assertEqual(
            room["account_data"]["events"],
            [
                {"type": "m.tag", "content": {"tags": {"m.server_notice": {}}}},
                {"type": "m.marked_unread", "content": {"unread": True}},
            ],
        )

    def test_tag_without_new_events(self) -> None:
        """A non-member who tags an announcement room gets `m.tag` on their next
        incremental sync, even when nothing else happened in the room.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]

        channel = self.make_request(
            "PUT",
            f"/user/{self.bob}/rooms/{self.room_id}/tags/m.favourite",
            {"order": 0.5},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [])
        self.assertEqual(
            room["account_data"]["events"],
            [
                {
                    "type": "m.tag",
                    "content": {
                        "tags": {"m.favourite": {"order": 0.5}, "m.server_notice": {}}
                    },
                }
            ],
        )

    def test_tag_removed_without_new_events(self) -> None:
        """A non-member who removes their last tag from an announcement room gets
        `m.tag` with only `m.server_notice` on their next incremental sync, even
        when nothing else happened in the room.
        """
        self._announce("hello")
        channel = self.make_request(
            "PUT",
            f"/user/{self.bob}/rooms/{self.room_id}/tags/m.favourite",
            {"order": 0.5},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        since = self._sync(self.bob_tok)["next_batch"]

        channel = self.make_request(
            "DELETE",
            f"/user/{self.bob}/rooms/{self.room_id}/tags/m.favourite",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [])
        self.assertEqual(
            room["account_data"]["events"],
            [{"type": "m.tag", "content": {"tags": {"m.server_notice": {}}}}],
        )

    def test_server_notice_tag_on_initial_sync(self) -> None:
        """A non-member gets the `m.server_notice` tag for an announcement room on
        an initial sync, without it being stored for them.
        """
        self._announce("hello")

        room = self._assert_delivered(self._sync(self.bob_tok), self.bob)
        self.assertEqual(
            room["account_data"]["events"],
            [{"type": "m.tag", "content": {"tags": {"m.server_notice": {}}}}],
        )
        self.assertEqual(
            self.get_success(self.store.get_tags_for_room(self.bob, self.room_id)), {}
        )

    def test_server_notice_tag_with_new_announcement(self) -> None:
        """A non-member gets the `m.server_notice` tag alongside a new announcement
        on an incremental sync.
        """
        self._announce("hello")
        since = self._sync(self.bob_tok)["next_batch"]
        event_id = self._announce("again")

        room = self._assert_delivered(self._sync(self.bob_tok, since), self.bob)
        self.assertEqual(self._timeline_ids(room), [event_id])
        self.assertEqual(
            room["account_data"]["events"],
            [{"type": "m.tag", "content": {"tags": {"m.server_notice": {}}}}],
        )

    def test_server_notice_tag_respects_filter(self) -> None:
        """A non-member whose filter hides `m.tag` doesn't get the `m.server_notice`
        tag, but still gets the announcement.
        """
        event_id = self._announce("hello")

        room = self._assert_delivered(
            self._sync(
                self.bob_tok,
                filter={"room": {"account_data": {"not_types": ["m.tag"]}}},
            ),
            self.bob,
        )
        self.assertIn(event_id, self._timeline_ids(room))
        self.assertEqual(room["account_data"]["events"], [])

    def test_server_notice_tag_not_sent_to_room_members(self) -> None:
        """A sender who is really joined to an announcement room doesn't get the
        `m.server_notice` tag.
        """
        self._announce("hello")

        response = self._sync(self.announcer_tok)
        room = response["rooms"]["join"][self.room_id]
        self.assertEqual(room["account_data"]["events"], [])

    def test_server_notice_tag_cannot_be_removed(self) -> None:
        """A user can't remove the `m.server_notice` tag from an announcement room,
        and still gets it on their next sync.
        """
        self._announce("hello")

        channel = self.make_request(
            "DELETE",
            f"/user/{self.bob}/rooms/{self.room_id}/tags/m.server_notice",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 403, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

        room = self._assert_delivered(self._sync(self.bob_tok), self.bob)
        self.assertEqual(
            room["account_data"]["events"],
            [{"type": "m.tag", "content": {"tags": {"m.server_notice": {}}}}],
        )

    def test_excluded_user_cannot_tag(self) -> None:
        """A user in `excluded_user_ids` has no membership in the announcement
        room to tag it with, and may remove `m.server_notice` from it.
        """
        self.config.rooms = [
            attr.evolve(self.config.rooms[0], excluded_user_ids=[self.bob])
        ]

        channel = self.make_request(
            "PUT",
            f"/user/{self.bob}/rooms/{self.room_id}/tags/m.favourite",
            {"order": 0.5},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 403, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

        channel = self.make_request(
            "DELETE",
            f"/user/{self.bob}/rooms/{self.room_id}/tags/m.server_notice",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

    def test_server_notice_tag_removable_from_other_rooms(self) -> None:
        """A user can still remove the `m.server_notice` tag from a room that isn't
        an announcement room.
        """
        other_room_id = self.helper.create_room_as(self.bob, tok=self.bob_tok)
        channel = self.make_request(
            "PUT",
            f"/user/{self.bob}/rooms/{other_room_id}/tags/m.server_notice",
            {},
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        channel = self.make_request(
            "DELETE",
            f"/user/{self.bob}/rooms/{other_room_id}/tags/m.server_notice",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

    def test_state_after(self) -> None:
        """With `use_state_after`, a non-member gets the synthetic join in
        `state_after`, including a former member whose real leave is in the
        window.
        """
        bob_since = self._sync(self.bob_tok, use_state_after=True)["next_batch"]
        former_since = self._sync(self.former_tok, use_state_after=True)["next_batch"]

        self.helper.leave(self.room_id, self.former, tok=self.former_tok)
        self._announce("hello")

        for tok, user_id, since in (
            (self.bob_tok, self.bob, bob_since),
            (self.former_tok, self.former, former_since),
        ):
            room = self._assert_delivered(
                self._sync(tok, since, use_state_after=True), user_id
            )
            self.assertNotIn("state", room)

    def test_lazy_loaded_members(self) -> None:
        """The synthetic join is sent when members are lazy-loaded."""
        self._announce("hello")

        self._assert_delivered(
            self._sync(
                self.bob_tok, filter={"room": {"state": {"lazy_load_members": True}}}
            ),
            self.bob,
        )

    def test_event_fields(self) -> None:
        """With an `event_fields` filter, the synthetic join is trimmed to the
        requested fields like every other event.
        """
        self._announce("hello")
        event_fields = ["type", "content", "state_key"]

        response = self._sync(self.bob_tok, filter={"event_fields": event_fields})
        room = response["rooms"]["join"][self.room_id]

        events = room["state"]["events"] + room["timeline"]["events"]
        own_memberships = [
            event
            for event in events
            if event["type"] == EventTypes.Member and event["state_key"] == self.bob
        ]
        self.assertEqual(
            own_memberships,
            [
                {
                    "type": EventTypes.Member,
                    "content": {"membership": Membership.JOIN},
                    "state_key": self.bob,
                }
            ],
        )
        for event in events:
            self.assertLessEqual(set(event), set(event_fields), event)

    def test_federation_event_format(self) -> None:
        """With the `federation` event format, the synthetic join carries the
        room ID like every other event.
        """
        self._announce("hello")

        response = self._sync(self.bob_tok, filter={"event_format": "federation"})
        room = response["rooms"]["join"][self.room_id]

        events = room["state"]["events"] + room["timeline"]["events"]
        own_memberships = [
            event
            for event in events
            if event["type"] == EventTypes.Member and event["state_key"] == self.bob
        ]
        self.assertEqual(len(own_memberships), 1, own_memberships)
        for event in events:
            self.assertEqual(event.get("room_id"), self.room_id, event)
