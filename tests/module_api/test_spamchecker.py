#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2025 New Vector, Ltd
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
from http import HTTPStatus
from typing import Literal

from parameterized import parameterized

from twisted.internet.testing import MemoryReactor

from synapse.api.constants import (
    EventContentFields,
    EventTypes,
    Membership,
    RestrictedJoinRuleTypes,
)
from synapse.api.room_versions import RoomVersions
from synapse.config.server import DEFAULT_ROOM_VERSION
from synapse.events import make_event_from_dict
from synapse.module_api import ALLOW, EventBase
from synapse.rest import admin, delayed_events, login, room, room_upgrade_rest_servlet
from synapse.server import HomeServer
from synapse.types import Codes, JsonDict
from synapse.util.clock import Clock
from synapse.util.duration import Duration

from tests import unittest
from tests.server import FakeChannel
from tests.unittest import HomeserverTestCase


class SpamCheckerTestCase(HomeserverTestCase):
    """Tests for the spam checker module API."""

    servlets = [
        room.register_servlets,
        admin.register_servlets,
        delayed_events.register_servlets,
        login.register_servlets,
        room_upgrade_rest_servlet.register_servlets,
    ]

    def prepare(
        self, reactor: MemoryReactor, clock: Clock, homeserver: HomeServer
    ) -> None:
        self._module_api = homeserver.get_module_api()
        self.user_id = self.register_user("user", "password")
        self.token = self.login("user", "password")

    def create_room(self, content: JsonDict) -> FakeChannel:
        channel = self.make_request(
            "POST",
            "/_matrix/client/r0/createRoom",
            content,
            access_token=self.token,
        )

        return channel

    def test_user_may_create_room(self) -> None:
        """Test that the user_may_create_room callback is called when a user
        creates a room, and that it receives the correct parameters.
        """

        async def user_may_create_room(
            user_id: str, room_config: JsonDict
        ) -> Literal["NOT_SPAM"] | Codes:
            self.last_room_config = room_config
            self.last_user_id = user_id
            return "NOT_SPAM"

        self._module_api.register_spam_checker_callbacks(
            user_may_create_room=user_may_create_room
        )

        expected_room_config = {"foo": "baa"}
        channel = self.create_room(expected_room_config)

        self.assertEqual(channel.code, 200)
        self.assertEqual(self.last_user_id, self.user_id)
        self.assertEqual(self.last_room_config, expected_room_config)

    def test_user_may_create_room_with_initial_state(self) -> None:
        """Test that the user_may_create_room callback is called when a user
        creates a room with some initial state events, and that it receives the correct parameters.
        """

        async def user_may_create_room(
            user_id: str, room_config: JsonDict
        ) -> Literal["NOT_SPAM"] | Codes:
            self.last_room_config = room_config
            self.last_user_id = user_id
            return "NOT_SPAM"

        self._module_api.register_spam_checker_callbacks(
            user_may_create_room=user_may_create_room
        )

        expected_room_config = {
            "foo": "baa",
            "initial_state": [
                {
                    "type": EventTypes.Topic,
                    "content": {EventContentFields.TOPIC: "foo"},
                }
            ],
        }
        channel = self.create_room(expected_room_config)

        self.assertEqual(channel.code, 200)
        self.assertEqual(self.last_user_id, self.user_id)
        self.assertEqual(self.last_room_config, expected_room_config)

    def test_user_may_create_room_on_upgrade(self) -> None:
        """Test that the user_may_create_room callback is called when a room is upgraded."""

        # First, create a room to upgrade.
        channel = self.create_room({EventContentFields.TOPIC: "foo"})

        self.assertEqual(channel.code, 200)
        room_id = channel.json_body["room_id"]

        async def user_may_create_room(
            user_id: str, room_config: JsonDict
        ) -> Literal["NOT_SPAM"] | Codes:
            self.last_room_config = room_config
            self.last_user_id = user_id
            return "NOT_SPAM"

        # Register the callback for spam checking.
        self._module_api.register_spam_checker_callbacks(
            user_may_create_room=user_may_create_room
        )

        # Now upgrade the room.
        channel = self.make_request(
            "POST",
            f"/_matrix/client/r0/rooms/{room_id}/upgrade",
            # This will upgrade a room to the same version, but that's fine.
            content={"new_version": DEFAULT_ROOM_VERSION},
            access_token=self.token,
        )

        # Check that the callback was called and the room was upgraded.
        self.assertEqual(channel.code, 200)
        self.assertEqual(self.last_user_id, self.user_id)
        # Check that the initial state received by callback contains the topic event.
        self.assertTrue(
            any(
                event.get("type") == EventTypes.Topic
                and event.get("state_key") == ""
                and event.get("content").get(EventContentFields.TOPIC) == "foo"
                for event in self.last_room_config["initial_state"]
            )
        )

    def test_user_may_create_room_disallowed(self) -> None:
        """Test that the codes response from user_may_create_room callback is respected
        and returned via the API.
        """

        async def user_may_create_room(
            user_id: str, room_config: JsonDict
        ) -> Literal["NOT_SPAM"] | Codes:
            self.last_room_config = room_config
            self.last_user_id = user_id
            return Codes.UNAUTHORIZED

        self._module_api.register_spam_checker_callbacks(
            user_may_create_room=user_may_create_room
        )

        expected_room_config = {"foo": "baa"}
        channel = self.create_room(expected_room_config)

        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], Codes.UNAUTHORIZED)
        self.assertEqual(self.last_user_id, self.user_id)
        self.assertEqual(self.last_room_config, expected_room_config)

    def test_user_may_create_room_compatibility(self) -> None:
        """Test that the user_may_create_room callback is called when a user
        creates a room for a module that uses the old callback signature
        (without the `room_config` parameter)
        """

        async def user_may_create_room(
            user_id: str,
        ) -> Literal["NOT_SPAM"] | Codes:
            self.last_user_id = user_id
            return "NOT_SPAM"

        self._module_api.register_spam_checker_callbacks(
            user_may_create_room=user_may_create_room
        )

        channel = self.create_room({"foo": "baa"})

        self.assertEqual(channel.code, 200)
        self.assertEqual(self.last_user_id, self.user_id)

    def test_user_may_send_state_event(self) -> None:
        """Test that the user_may_send_state_event callback is called when a state event
        is sent, and that it receives the correct parameters.
        """

        async def user_may_send_state_event(
            user_id: str,
            room_id: str,
            event_type: str,
            state_key: str,
            content: JsonDict,
        ) -> Literal["NOT_SPAM"] | Codes:
            self.last_user_id = user_id
            self.last_room_id = room_id
            self.last_event_type = event_type
            self.last_state_key = state_key
            self.last_content = content
            return "NOT_SPAM"

        self._module_api.register_spam_checker_callbacks(
            user_may_send_state_event=user_may_send_state_event
        )

        channel = self.create_room({})

        self.assertEqual(channel.code, 200)

        room_id = channel.json_body["room_id"]

        event_type = "test.event.type"
        state_key = "test.state.key"
        channel = self.make_request(
            "PUT",
            "/_matrix/client/r0/rooms/%s/state/%s/%s"
            % (
                room_id,
                event_type,
                state_key,
            ),
            content={"foo": "bar"},
            access_token=self.token,
        )

        self.assertEqual(channel.code, 200)
        self.assertEqual(self.last_user_id, self.user_id)
        self.assertEqual(self.last_room_id, room_id)
        self.assertEqual(self.last_event_type, event_type)
        self.assertEqual(self.last_state_key, state_key)
        self.assertEqual(self.last_content, {"foo": "bar"})

    def test_user_may_send_state_event_disallows(self) -> None:
        """Test that the user_may_send_state_event callback is called when a state event
        is sent, and that the response is honoured.
        """

        async def user_may_send_state_event(
            user_id: str,
            room_id: str,
            event_type: str,
            state_key: str,
            content: JsonDict,
        ) -> Literal["NOT_SPAM"] | Codes:
            return Codes.FORBIDDEN

        self._module_api.register_spam_checker_callbacks(
            user_may_send_state_event=user_may_send_state_event
        )

        channel = self.create_room({})

        self.assertEqual(channel.code, 200)

        room_id = channel.json_body["room_id"]

        event_type = "test.event.type"
        state_key = "test.state.key"
        channel = self.make_request(
            "PUT",
            "/_matrix/client/r0/rooms/%s/state/%s/%s"
            % (
                room_id,
                event_type,
                state_key,
            ),
            content={"foo": "bar"},
            access_token=self.token,
        )

        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], Codes.FORBIDDEN)

    @parameterized.expand((False, True))
    @unittest.override_config({"max_event_delay_duration": "24h"})
    def test_user_may_send_state_event_with_delay(self, send_manually: bool) -> None:
        """Test that the user_may_send_state_event callback is called when a delayed state event
        is sent (not when it is scheduled), and that it receives the correct parameters.
        """

        async def user_may_send_state_event(
            user_id: str,
            room_id: str,
            event_type: str,
            state_key: str,
            content: JsonDict,
        ) -> Literal["NOT_SPAM"] | Codes:
            self.did_spam_check = True
            self.last_user_id = user_id
            self.last_room_id = room_id
            self.last_event_type = event_type
            self.last_state_key = state_key
            self.last_content = content
            return "NOT_SPAM"

        self._module_api.register_spam_checker_callbacks(
            user_may_send_state_event=user_may_send_state_event
        )
        self.did_spam_check = False

        channel = self.create_room({})

        self.assertEqual(channel.code, 200)

        room_id = channel.json_body["room_id"]

        event_type = "test.event.type"
        state_key = "test.state.key"
        delay = Duration(seconds=10)
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/unstable/org.matrix.msc4140/rooms/{room_id}/delayed_event/{event_type}/mid",
            content={
                "delay_ms": delay.as_millis(),
                "state_key": state_key,
                "content": {"foo": "bar"},
            },
            access_token=self.token,
        )

        self.assertEqual(channel.code, 200)
        self.assertFalse(self.did_spam_check)

        delay_id = channel.json_body["delay_id"]

        if send_manually:
            channel = self.make_request(
                "POST",
                f"/_matrix/client/unstable/org.matrix.msc4140/delayed_events/{delay_id}/send",
                access_token=self.token,
            )
        else:
            # Advance time enough so the delayed event is sent
            self.reactor.advance(delay.as_secs())

        self.assertEqual(channel.code, 200)
        self.assertTrue(self.did_spam_check)
        self.assertEqual(self.last_user_id, self.user_id)
        self.assertEqual(self.last_room_id, room_id)
        self.assertEqual(self.last_event_type, event_type)
        self.assertEqual(self.last_state_key, state_key)
        self.assertEqual(self.last_content, {"foo": "bar"})

    @parameterized.expand((False, True))
    @unittest.override_config({"max_event_delay_duration": "24h"})
    def test_user_may_send_state_event_disallows_with_delay(
        self, send_manually: bool
    ) -> None:
        """Test that the user_may_send_state_event callback is called when a delayed state event
        is sent (not when it is scheduled), and that the response is honoured.
        """

        async def user_may_send_state_event(
            user_id: str,
            room_id: str,
            event_type: str,
            state_key: str,
            content: JsonDict,
        ) -> Literal["NOT_SPAM"] | Codes:
            return Codes.FORBIDDEN

        self._module_api.register_spam_checker_callbacks(
            user_may_send_state_event=user_may_send_state_event
        )
        self.did_spam_check = False

        channel = self.create_room({})

        self.assertEqual(channel.code, 200)

        room_id = channel.json_body["room_id"]

        event_type = "test.event.type"
        state_key = "test.state.key"
        delay = Duration(seconds=10)
        channel = self.make_request(
            "PUT",
            f"/_matrix/client/unstable/org.matrix.msc4140/rooms/{room_id}/delayed_event/{event_type}/mid",
            content={
                "delay_ms": delay.as_millis(),
                "state_key": state_key,
                "content": {"foo": "bar"},
            },
            access_token=self.token,
        )

        self.assertEqual(channel.code, 200)
        self.assertFalse(self.did_spam_check)

        delay_id = channel.json_body["delay_id"]

        if send_manually:
            channel = self.make_request(
                "POST",
                f"/_matrix/client/unstable/org.matrix.msc4140/delayed_events/{delay_id}/send",
                access_token=self.token,
            )
            self.assertEqual(channel.code, 403)
            self.assertEqual(channel.json_body["errcode"], Codes.FORBIDDEN)
        else:
            # Advance time enough so the delayed event is sent
            self.reactor.advance(delay.as_secs())

        # The state should not have been set by the delayed event
        channel = self.make_request(
            "GET",
            f"/_matrix/client/r0/rooms/{room_id}/state/{event_type}/{state_key}",
            access_token=self.token,
        )
        self.assertEqual(channel.code, 404)


class FederatedEventSpamCheckMetadataTestCase(unittest.FederatingHomeserverTestCase):
    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self._module_api = hs.get_module_api()
        self._store = hs.get_datastores().main
        self._storage_controllers = hs.get_storage_controllers()
        self._federation_event_handler = hs.get_federation_event_handler()
        self._federation_server = hs.get_federation_server()
        self._state_handler = hs.get_state_handler()
        self._persistence_controller = hs.get_storage_controllers().persistence

        # Create a room
        user1_id = self.register_user("user1", "pass")
        user1_tok = self.login(user1_id, "pass")
        self.room_id = self.helper.create_room_as(
            user1_id,
            tok=user1_tok,
            is_public=True,
            room_version=RoomVersions.V10.identifier,
        )

        # Prepare a join for the 'remote' user
        state_map = self.get_success(
            self._storage_controllers.state.get_current_state(self.room_id)
        )
        forward_extremity_event_ids = self.get_success(
            self.hs.get_datastores().main.get_latest_event_ids_in_room(self.room_id)
        )
        self.remote_user_id = f"@remoteuser:{self.OTHER_SERVER_NAME}"
        self.remote_user_join_event = make_event_from_dict(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": self.room_id,
                    "sender": self.remote_user_id,
                    "state_key": self.remote_user_id,
                    "depth": 1000,
                    "origin_server_ts": 1,
                    "type": EventTypes.Member,
                    "content": {"membership": Membership.JOIN},
                    "auth_events": [
                        state_map[(EventTypes.Create, "")].event_id,
                        state_map[(EventTypes.JoinRules, "")].event_id,
                    ],
                    "prev_events": list(forward_extremity_event_ids),
                }
            ),
            room_version=RoomVersions.V10,
        )

        # Send the join
        self.get_success(
            self._federation_event_handler.on_receive_pdu(
                self.OTHER_SERVER_NAME, self.remote_user_join_event
            )
        )

        # Check the join made it to the 'local' view of the room
        self.helper.get_event(
            room_id=self.room_id,
            event_id=self.remote_user_join_event.event_id,
            tok=user1_tok,
            expect_code=HTTPStatus.OK,
        )

    def test_federated_events_with_spam_checker_metadata(self) -> None:
        """
        Simulates receiving spammy and non-spammy events over federation,
        then checks their `spam_checker_spammy` flag is set properly.
        """

        async def check_event_for_spam(event: EventBase) -> Literal["NOT_SPAM"] | Codes:
            if event.type == EventTypes.Message:
                if "ham" not in event.content["body"]:
                    return Codes.FORBIDDEN
            return "NOT_SPAM"

        # Register a spam checker callback that only allows messages with 'ham'
        self._module_api.register_spam_checker_callbacks(
            check_event_for_spam=check_event_for_spam
        )

        # Prepare a spammy and a non-spammy event.
        forward_extremity_event_ids = self.get_success(
            self._store.get_latest_event_ids_in_room(self.room_id)
        )
        state_map = self.get_success(
            self._storage_controllers.state.get_current_state(self.room_id)
        )
        spammy_event = make_event_from_dict(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": self.room_id,
                    "sender": self.remote_user_id,
                    "depth": 2000,
                    "origin_server_ts": 2,
                    "type": EventTypes.Message,
                    "content": {"body": "this is spam", "msgtype": "m.text"},
                    "auth_events": [
                        state_map[(EventTypes.Create, "")].event_id,
                        state_map[(EventTypes.JoinRules, "")].event_id,
                        state_map[(EventTypes.Member, self.remote_user_id)].event_id,
                    ],
                    "prev_events": list(forward_extremity_event_ids),
                }
            ),
            room_version=RoomVersions.V10,
        )
        non_spammy_event = make_event_from_dict(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": self.room_id,
                    "sender": self.remote_user_id,
                    "depth": 2000,
                    "origin_server_ts": 2,
                    "type": EventTypes.Message,
                    "content": {"body": "delicious ham", "msgtype": "m.text"},
                    "auth_events": [
                        state_map[(EventTypes.Create, "")].event_id,
                        state_map[(EventTypes.JoinRules, "")].event_id,
                        state_map[(EventTypes.Member, self.remote_user_id)].event_id,
                    ],
                    "prev_events": list(forward_extremity_event_ids),
                }
            ),
            room_version=RoomVersions.V10,
        )

        # Receive these events over federation
        # We need to let the federation server have them because it will
        # invoke `_check_sigs_and_hash` which invokes the spam checker.
        self.get_success(
            self._federation_server._handle_received_pdu(
                self.OTHER_SERVER_NAME, spammy_event
            )
        )
        self.get_success(
            self._federation_server._handle_received_pdu(
                self.OTHER_SERVER_NAME, non_spammy_event
            )
        )

        # Retrieve the events from the database
        retrieved_spammy_event = self.get_success(
            self._store.get_event(spammy_event.event_id, allow_rejected=True)
        )
        retrieved_non_spammy_event = self.get_success(
            self._store.get_event(non_spammy_event.event_id, allow_rejected=True)
        )

        # Assert the spammy flags (and soft-failed flags, for good measure) are set properly
        self.assertTrue(
            retrieved_spammy_event.internal_metadata.spam_checker_spammy,
            "Spammy inbound event should be marked as spam_checker_spammy!",
        )
        self.assertTrue(
            retrieved_spammy_event.internal_metadata.is_soft_failed(),
            "Spammy inbound event should be soft-failed.",
        )

        self.assertFalse(
            retrieved_non_spammy_event.internal_metadata.spam_checker_spammy,
            "Non-spammy inbound event should not be marked as spam_checker_spammy!",
        )
        self.assertFalse(
            retrieved_non_spammy_event.internal_metadata.is_soft_failed(),
            "Non-spammy inbound event should not be soft-failed.",
        )


class RestrictedJoinSpamCheckerTestCase(unittest.FederatingHomeserverTestCase):
    """Tests for the `user_may_join_restricted_room` spam checker callback."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self._module_api = hs.get_module_api()
        self._storage_controllers = hs.get_storage_controllers()

        self.creator = self.register_user("creator", "pass")
        self.creator_tok = self.login("creator", "pass")
        self.joiner = self.register_user("joiner", "pass")
        self.joiner_tok = self.login("joiner", "pass")

        self.space_id = self.helper.create_room_as(
            self.creator, tok=self.creator_tok, is_public=True
        )
        self.allow = [
            {"type": RestrictedJoinRuleTypes.ROOM_MEMBERSHIP, "room_id": self.space_id},
            {"type": "org.example.custom"},
        ]
        self.join_rules = {"join_rule": "restricted", "allow": self.allow}
        self.room_id = self.helper.create_room_as(
            self.creator,
            tok=self.creator_tok,
            room_version=RoomVersions.V12.identifier,
            extra_content={
                "initial_state": [
                    {
                        "type": EventTypes.JoinRules,
                        "state_key": "",
                        "content": self.join_rules,
                    }
                ]
            },
        )
        self.calls: list[tuple[str, str, JsonDict]] = []

    def _register(self, *results: object) -> None:
        for result in results:

            async def callback(
                user_id: str,
                room_id: str,
                join_rules: JsonDict,
                result: object = result,
            ) -> object:
                self.calls.append((user_id, room_id, join_rules))
                return result

            self._module_api.register_spam_checker_callbacks(
                user_may_join_restricted_room=callback  # type: ignore[arg-type]
            )

    def _join(self) -> FakeChannel:
        return self.make_request(
            "POST",
            f"/_matrix/client/v3/join/{self.room_id}",
            {},
            access_token=self.joiner_tok,
        )

    def test_allow(self) -> None:
        """ALLOW lets a user join without meeting any allow condition."""
        self._register(ALLOW)

        channel = self._join()

        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertEqual(
            self.calls,
            [
                (
                    self.joiner,
                    self.room_id,
                    self.join_rules,
                )
            ],
        )

    def test_deny_overrides_satisfied_condition(self) -> None:
        """A rejection applies even if the user meets an allow condition."""
        self.helper.join(self.space_id, self.joiner, tok=self.joiner_tok)
        self._register((Codes.FORBIDDEN, {"another_field": "12345"}))

        channel = self._join()

        self.assertEqual(channel.code, HTTPStatus.FORBIDDEN, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], Codes.FORBIDDEN)
        self.assertEqual(channel.json_body["another_field"], "12345")

    def test_not_spam_falls_back_to_builtin_check(self) -> None:
        """NOT_SPAM leaves the decision to Synapse's own allow condition checks."""
        self._register("NOT_SPAM")
        self.helper.join(self.space_id, self.joiner, tok=self.joiner_tok)

        channel = self._join()

        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertEqual(len(self.calls), 1)

    def test_not_spam_without_matching_condition(self) -> None:
        """NOT_SPAM keeps the existing behaviour for users who meet no condition."""
        self._register("NOT_SPAM")

        channel = self._join()

        self.assertNotEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertEqual(len(self.calls), 1)

    def test_invalid_return_value_rejects(self) -> None:
        """An unexpected return value, including a boolean, rejects the join."""
        self.helper.join(self.space_id, self.joiner, tok=self.joiner_tok)
        self._register(True)

        channel = self._join()

        self.assertEqual(channel.code, HTTPStatus.FORBIDDEN, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], Codes.FORBIDDEN)

    def test_first_opinion_wins(self) -> None:
        """Callbacks run in order and the first one with an opinion decides."""
        self._register("NOT_SPAM", "ALLOW", Codes.FORBIDDEN)

        channel = self._join()

        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertEqual(len(self.calls), 2)

    def test_not_called_for_invited_user(self) -> None:
        """The callback is skipped for users who already have an invite."""
        self._register(Codes.FORBIDDEN)
        self.helper.invite(
            self.room_id, self.creator, self.joiner, tok=self.creator_tok
        )

        channel = self._join()

        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertEqual(self.calls, [])

    def _make_join(self, joining_user: str) -> FakeChannel:
        return self.make_signed_federation_request(
            "GET",
            f"/_matrix/federation/v1/make_join/{self.room_id}/{joining_user}"
            f"?ver={RoomVersions.V12.identifier}",
        )

    def test_remote_allow(self) -> None:
        """ALLOW lets a remote user join via make_join and send_join."""
        self._register("ALLOW")
        joining_user = f"@remoteuser:{self.OTHER_SERVER_NAME}"

        channel = self._make_join(joining_user)
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        join_event_dict = channel.json_body["event"]
        self.assertEqual(
            join_event_dict["content"][EventContentFields.AUTHORISING_USER],
            self.creator,
        )
        self.add_hashes_and_signatures_from_other_server(
            join_event_dict, RoomVersions.V12
        )
        channel = self.make_signed_federation_request(
            "PUT",
            f"/_matrix/federation/v2/send_join/{self.room_id}/x",
            content=join_event_dict,
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        state = self.get_success(
            self._storage_controllers.state.get_current_state(self.room_id)
        )
        self.assertEqual(state[(EventTypes.Member, joining_user)].membership, "join")
        self.assertEqual(
            self.calls,
            [(joining_user, self.room_id, self.join_rules)] * 2,
        )

    def test_remote_deny(self) -> None:
        """A rejection is returned to the remote server at make_join."""
        self._register((Codes.FORBIDDEN, {"another_field": "12345"}))

        channel = self._make_join(f"@remoteuser:{self.OTHER_SERVER_NAME}")

        self.assertEqual(channel.code, HTTPStatus.FORBIDDEN, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], Codes.FORBIDDEN)
