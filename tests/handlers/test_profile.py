#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2014-2016 OpenMarket Ltd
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
from typing import Any, Awaitable, Callable
from unittest.mock import ANY, AsyncMock, Mock, patch

from parameterized import parameterized

from twisted.internet.defer import Deferred
from twisted.internet.testing import MemoryReactor

import synapse.types
from synapse.api.constants import (
    EduTypes,
    EventTypes,
    ProfileFields,
    ProfileUpdateAction,
)
from synapse.api.errors import AuthError, Codes, SynapseError
from synapse.logging.context import make_deferred_yieldable
from synapse.replication.tcp.streams._base import ProfileUpdatesStream
from synapse.rest import admin
from synapse.rest.client import knock, login, room
from synapse.server import HomeServer
from synapse.storage.databases.main.profile import ProfileUpdate
from synapse.types import JsonDict, StreamKeyType, UserID
from synapse.types.state import StateFilter
from synapse.util.clock import Clock
from synapse.util.duration import Duration
from synapse.util.task_scheduler import TaskStatus

from tests import unittest
from tests.unittest import override_config


def _expect_edu_transaction(
    edu_type: str, content: JsonDict, origin: str = "test"
) -> JsonDict:
    return {
        "origin": origin,
        "origin_server_ts": ANY,
        "pdus": [],
        "edus": [{"edu_type": edu_type, "content": content}],
    }


class ProfileFederationTestCase(unittest.HomeserverTestCase):
    """Tests sending profile updates over federation."""

    servlets = [
        admin.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        # Transaction IDs are based on the time the homeserver was created, so start
        # from a known time.
        self.reactor.pump((1000,))

        self.mock_federation_client = AsyncMock(spec=["put_json", "agent"])
        self.mock_federation_client.put_json = AsyncMock(return_value={})

        return self.setup_test_homeserver(
            federation_http_client=self.mock_federation_client,
        )

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.handler = hs.get_profile_handler()

        self.frank = UserID.from_string("@1234abcd:test")
        self.register_user(self.frank.localpart, "frankpassword")

        # Pretend that Frank shares a room with a user on a remote server.
        self.hosts_in_room = {"test", "remote"}
        hs.get_datastores().main.get_rooms_for_user = AsyncMock(
            return_value=frozenset({"!room:test"})
        )
        hs.get_storage_controllers().state.get_current_hosts_in_room_or_partial_state_approximation = AsyncMock(  # type: ignore[method-assign]
            return_value=self.hosts_in_room
        )

    @override_config(
        {
            "include_profile_updates_in_sync": True,
            "federation_sender_instances": None,
        }
    )
    def test_profile_update_edu_delivered(self) -> None:
        """Profile updates are added to the federation queue for EDU sending."""
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )
        self.reactor.advance(0)
        self.mock_federation_client.put_json.assert_called_once_with(
            "remote",
            path="/_matrix/federation/v1/send/1000000",
            data=_expect_edu_transaction(
                EduTypes.PROFILE_UPDATE,
                content={
                    "user_id": self.frank.to_string(),
                    "fields": {
                        "displayname": "Frank",
                    },
                },
            ),
            json_data_callback=ANY,
            long_retries=True,
            try_trailing_slash_on_400=True,
            backoff_on_all_error_codes=True,
        )

    def _set_frank_field(self, field_name: str, new_value: str) -> None:
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value=new_value,
            )
        )

    def _block_sending_to(self, blocked_destination: str) -> "Deferred[None]":
        """Make transactions to the given destination hang until the returned deferred
        is resolved."""
        unblock: "Deferred[None]" = Deferred()

        async def put_json(destination: str, **kwargs: Any) -> JsonDict:
            if destination == blocked_destination:
                await make_deferred_yieldable(unblock)
            return {}

        self.mock_federation_client.put_json.side_effect = put_json
        return unblock

    def _get_sent_edus(self, destination: str) -> list[list[JsonDict]]:
        """Get the EDUs in each transaction sent to the given destination."""
        return [
            call.kwargs["data"]["edus"]
            for call in self.mock_federation_client.put_json.call_args_list
            if call.args[0] == destination
        ]

    def _profile_edu(self, fields: JsonDict) -> JsonDict:
        return {
            "edu_type": EduTypes.PROFILE_UPDATE,
            "content": {"user_id": self.frank.to_string(), "fields": fields},
        }

    @override_config(
        {
            "include_profile_updates_in_sync": True,
            "federation_sender_instances": None,
        }
    )
    def test_profile_update_edu_merges_multiple_updates(self) -> None:
        """Updates queued while a transaction is in flight are merged into one EDU."""
        unblock = self._block_sending_to("remote")

        # The first update is sent immediately, and the rest have to wait for it.
        self._set_frank_field(ProfileFields.DISPLAYNAME, "Frank")
        self._set_frank_field(ProfileFields.DISPLAYNAME, "Frank 2")
        self._set_frank_field("somethingelse", "a value")
        self._set_frank_field(ProfileFields.DISPLAYNAME, "Frank 3")
        first_transaction = [self._profile_edu({"displayname": "Frank"})]
        self.assertEqual(self._get_sent_edus("remote"), [first_transaction])

        unblock.callback(None)
        self.pump()

        # The latest value should win for fields that were updated multiple times.
        self.assertEqual(
            self._get_sent_edus("remote"),
            [
                first_transaction,
                [
                    self._profile_edu(
                        {"displayname": "Frank 3", "somethingelse": "a value"}
                    )
                ],
            ],
        )

    @override_config(
        {
            "include_profile_updates_in_sync": True,
            "federation_sender_instances": None,
        }
    )
    def test_profile_update_edu_delivered_for_deleted_field(self) -> None:
        """Removed fields are sent as `null`."""
        self._set_frank_field("somethingelse", "a value")
        self.mock_federation_client.put_json.reset_mock()

        self.get_success(
            self.handler.delete_profile_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name="somethingelse",
            )
        )
        self.pump()

        self.assertEqual(
            self._get_sent_edus("remote"),
            [[self._profile_edu({"somethingelse": None})]],
        )

    def _replicate_frank_updates(self, *field_names: str) -> None:
        """Pretend that another instance changed the given fields, each in their own
        row of a single batch."""
        store = self.hs.get_datastores().main
        # This doesn't work with `get_rooms_for_user` mocked out.
        store.get_rooms_for_users = AsyncMock(return_value={})  # type: ignore[method-assign]

        self.get_success(
            self.hs.get_replication_data_handler().on_rdata(
                ProfileUpdatesStream.NAME,
                "another_instance",
                store.get_max_profile_updates_stream_id() + 1,
                [
                    ProfileUpdatesStream.parse_row(
                        [self.frank.to_string(), ProfileUpdateAction.UPDATE, [name]]
                    )
                    for name in field_names
                ],
            )
        )
        self.pump()

    @override_config(
        {
            "include_profile_updates_in_sync": True,
            "federation_sender_instances": None,
        }
    )
    def test_profile_updates_from_replication_with_deleted_field(self) -> None:
        """A removed field doesn't stop other replicated updates from being sent."""
        self._set_frank_field("somethingelse", "a value")
        self.mock_federation_client.put_json.reset_mock()

        self._replicate_frank_updates("deleted", "somethingelse")

        merged_fields: JsonDict = {}
        for edus in self._get_sent_edus("remote"):
            for edu in edus:
                self.assertEqual(edu["content"]["user_id"], self.frank.to_string())
                merged_fields.update(edu["content"]["fields"])
        self.assertEqual(merged_fields, {"deleted": None, "somethingelse": "a value"})

    @override_config(
        {
            "include_profile_updates_in_sync": True,
            "federation_sender_instances": None,
        }
    )
    def test_profile_updates_from_replication_with_deleted_profile(self) -> None:
        """Fields are sent as removed if the whole profile has since been deleted."""
        self.get_success(self.hs.get_datastores().main.delete_profile(self.frank))

        self._replicate_frank_updates("somethingelse")

        self.assertEqual(
            self._get_sent_edus("remote"),
            [[self._profile_edu({"somethingelse": None})]],
        )


class ProfileTestCase(unittest.HomeserverTestCase):
    """Tests profile management."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        knock.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.mock_federation = AsyncMock()
        self.mock_registry = Mock()

        self.query_handlers: dict[str, Callable[[dict], Awaitable[JsonDict]]] = {}

        def register_query_handler(
            query_type: str, handler: Callable[[dict], Awaitable[JsonDict]]
        ) -> None:
            self.query_handlers[query_type] = handler

        self.mock_registry.register_query_handler = register_query_handler
        self.mock_hs_notifier = Mock()

        hs = self.setup_test_homeserver(
            notifier=self.mock_hs_notifier,
            federation_client=self.mock_federation,
            federation_server=Mock(),
            federation_registry=self.mock_registry,
        )
        return hs

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.store = hs.get_datastores().main
        self.storage_controllers = self.hs.get_storage_controllers()
        self.task_scheduler = hs.get_task_scheduler()

        self.frank = UserID.from_string("@1234abcd:test")
        self.bob = UserID.from_string("@4567:test")
        self.alice = UserID.from_string("@alice:remote")

        self.register_user(self.frank.localpart, "frankpassword")
        self.frank_token = self.login(self.frank.localpart, "frankpassword")

        self.handler = hs.get_profile_handler()
        self.on_new_event = self.mock_hs_notifier.on_new_event

    def test_get_my_name(self) -> None:
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )

        displayname = self.get_success(self.handler.get_displayname(self.frank))

        self.assertEqual("Frank", displayname)

    def test_set_my_name(self) -> None:
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank Jr.",
            )
        )

        self.assertEqual(
            (self.get_success(self.store.get_profile_displayname(self.frank))),
            "Frank Jr.",
        )

        # Set displayname again
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )

        self.assertEqual(
            (self.get_success(self.store.get_profile_displayname(self.frank))),
            "Frank",
        )

        # Set displayname to an empty string
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="",
            )
        )

        self.assertIsNone(
            self.get_success(self.store.get_profile_displayname(self.frank))
        )

    def test_update_room_membership_on_set_displayname(self) -> None:
        """Test that `set_displayname` updates membership events in rooms."""

        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )

        room_id = self.helper.create_room_as(
            self.frank.to_string(), tok=self.frank_token
        )

        state_tuple = (EventTypes.Member, self.frank.to_string())

        membership = self.get_success(
            self.storage_controllers.state.get_current_state(
                room_id, StateFilter.from_types([state_tuple])
            )
        )
        self.assertEqual(membership[state_tuple].content["displayname"], "Frank")

        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank Jr.",
            )
        )

        membership = self.get_success(
            self.storage_controllers.state.get_current_state(
                room_id, StateFilter.from_types([state_tuple])
            )
        )
        self.assertEqual(membership[state_tuple].content["displayname"], "Frank Jr.")

    @parameterized.expand(
        [
            ["displayname", "Frank"],
            ["avatar_url", "mxc://foobar"],
            ["m.status", '{"text": "Holiday", "emoji": "🏖"}'],
        ]
    )
    def test_update_profile_does_not_update_stream_on_set_field_if_include_profile_updates_in_sync_not_enabled(
        self,
        field_name: str,
        new_value: str,
    ) -> None:
        """Test that profile updates don't get recorded in the profile updates stream
        if `include_profile_updates_in_sync` is not enabled."""
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value=new_value,
            )
        )
        updates = self.get_success(
            self.store.get_updated_profile_updates(
                from_id=1,
                to_id=2,
                limit=1,
            )
        )
        self.assertEqual(len(updates), 0)

    @parameterized.expand(
        [
            ["displayname", "Frank"],
            ["avatar_url", "mxc://foobar"],
            ["m.status", '{"text": "Holiday", "emoji": "🏖"}'],
        ]
    )
    def test_update_profile_does_not_notify_notifier_on_set_field_if_include_profile_updates_in_sync_not_enabled(
        self,
        field_name: str,
        new_value: str,
    ) -> None:
        """Test that profile updates do not cause the profile updates stream notifier
        to wake up if `include_profile_updates_in_sync` is not enabled."""
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value=new_value,
            )
        )

        calls_found = [
            call
            for call in self.on_new_event.mock_calls
            if call.args[0] == StreamKeyType.PROFILE_UPDATES
        ]
        self.assertEqual(len(calls_found), 0)

    @parameterized.expand(
        [
            ["displayname", "Frank"],
            ["avatar_url", "mxc://foobar"],
            ["m.status", '{"text": "Holiday", "emoji": "🏖"}'],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_update_profile_does_notify_notifier_on_set_field_if_user_not_in_rooms(
        self, field_name: str, new_value: str
    ) -> None:
        """Test that profile updates does cause the profile updates stream notifier
        to wake up if the user is not in any rooms, if `include_profile_updates_in_sync`
        is enabled."""
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value=new_value,
            )
        )
        calls_found = [
            call
            for call in self.on_new_event.mock_calls
            if call.args[0] == StreamKeyType.PROFILE_UPDATES
        ]
        self.assertEqual(len(calls_found), 1)

    @override_config({"include_profile_updates_in_sync": True})
    def test_update_profile_does_notify_notifier_on_delete_profile_field_if_user_not_in_rooms(
        self,
    ) -> None:
        """Test that profile updates does cause the profile updates stream notifier
        to wake up if the user is not in any rooms, if `include_profile_updates_in_sync`
        is enabled."""
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name="field",
                new_value="value",
            )
        )
        self.on_new_event.reset_mock()
        self.get_success(
            self.handler.delete_profile_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name="field",
            )
        )
        calls_found = [
            call
            for call in self.on_new_event.mock_calls
            if call.args[0] == StreamKeyType.PROFILE_UPDATES
        ]
        self.assertEqual(len(calls_found), 1)

    @parameterized.expand(
        [
            ["displayname", "Frank"],
            ["avatar_url", "mxc://foobar"],
            ["m.status", '{"text": "Holiday", "emoji": "🏖"}'],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_update_profile_updates_stream_on_set_field(
        self, field_name: str, new_value: str
    ) -> None:
        """Test that profile updates get recorded in the profile updates stream if
        `include_profile_updates_in_sync` is enabled."""
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value=new_value,
            )
        )
        updates = self.get_success(
            self.store.get_updated_profile_updates(
                from_id=1,
                to_id=2,
                limit=1,
            )
        )
        self.assertEqual(
            updates[0],
            (
                2,
                "@1234abcd:test",
                ProfileUpdateAction.UPDATE.value,
                {field_name},
            ),
        )

        fields_updates = self.get_success(
            # FIXME this function should be deleted, it's not used.
            # Adapt this test to use the right one.
            self.store.get_profile_updates_for_fields(
                from_id=1,
                to_id=2,
                field_names={field_name},
            )
        )
        self.assertEqual(
            fields_updates[0],
            ProfileUpdate(
                stream_id=2,
                user_id="@1234abcd:test",
                action=ProfileUpdateAction.UPDATE.value,
                affected_fields=frozenset({field_name}),
            ),
        )

        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value="",
            )
        )
        delete_updates = self.get_success(
            self.store.get_updated_profile_updates(
                from_id=2,
                to_id=3,
                limit=1,
            )
        )
        self.assertEqual(
            delete_updates[0],
            (3, "@1234abcd:test", ProfileUpdateAction.UPDATE.value, {field_name}),
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_update_profile_set_field_writes_to_per_user_profile_tracking_table(
        self,
    ) -> None:
        """Test that profiles updates get recorded in the 'per user' profile updates
        stream tracking table, if `include_profile_updates_in_sync` is enabled."""
        self.register_user("roger", "password")
        roger_token = self.login("roger", "password")
        self.register_user("millie", "password")
        millie_token = self.login("millie", "password")
        room_id = self.helper.create_room_as(
            room_creator=self.frank.to_string(),
            tok=self.frank_token,
        )
        self.helper.join(room_id, "@roger:test", tok=roger_token)
        self.helper.join(room_id, "@millie:test", tok=millie_token)
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name="m.status",
                new_value='{"text": "Holiday"}',
            )
        )
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@roger:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=3,
                    user_id="@millie:test",
                    action="joined_room",
                    affected_fields=None,
                ),
                ProfileUpdate(
                    stream_id=4,
                    user_id=self.frank.to_string(),
                    action="update",
                    affected_fields=frozenset({"m.status"}),
                ),
            ],
        )
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@millie:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=4,
                    user_id=self.frank.to_string(),
                    action="update",
                    affected_fields=frozenset({"m.status"}),
                ),
            ],
        )
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id=self.frank.to_string(),
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=2,
                    user_id="@roger:test",
                    action="joined_room",
                    affected_fields=None,
                ),
                ProfileUpdate(
                    stream_id=3,
                    user_id="@millie:test",
                    action="joined_room",
                    affected_fields=None,
                ),
                ProfileUpdate(
                    stream_id=4,
                    user_id=self.frank.to_string(),
                    action="update",
                    affected_fields=frozenset({"m.status"}),
                ),
            ],
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_membership_addition_to_room_adds_the_right_join_action_to_profile_streams(
        self,
    ) -> None:
        """Test that a membership event, which adds a user as joined to a room,
        adds the relevant joined action to the profile update stream tables.

        Here we consider join, knock and invite to all be additions to the room
        list of members for answering the question "which profiles should we send
        information about to clients based on memberships appearing".
        """
        self.register_user("roger", "password")
        roger_token = self.login("roger", "password")
        room_id = self.helper.create_room_as(
            room_creator=self.frank.to_string(),
            tok=self.frank_token,
        )

        self.helper.join(room_id, "@roger:test", tok=roger_token)

        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id=self.frank.to_string(),
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=2,
                    user_id="@roger:test",
                    action="joined_room",
                    affected_fields=None,
                ),
            ],
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_previous_profile_updates_stream_rows_cleared_if_no_longer_sharing_a_room(
        self,
    ) -> None:
        """Test that previous profile update stream rows are removed for a user if
        the user no longer shares rooms with another user, if
        `include_profile_updates_in_sync` is enabled.

        This test ensures that when a user leaves a room, we clear all old profile
        update rows of users who the user no longer shares rooms with, to avoid
        leaking any further profile field updates from those users.
        """
        self.register_user("roger", "password")
        roger_token = self.login("roger", "password")
        self.register_user("millie", "password")
        millie_token = self.login("millie", "password")
        self.register_user("gracie", "password")
        gracie_token = self.login("gracie", "password")
        room_id = self.helper.create_room_as(
            room_creator=self.frank.to_string(),
            tok=self.frank_token,
        )
        room_with_millie_id = self.helper.create_room_as(
            room_creator=self.frank.to_string(),
            tok=self.frank_token,
        )
        self.helper.join(room_id, "@roger:test", tok=roger_token)
        self.helper.join(room_with_millie_id, "@millie:test", tok=millie_token)
        self.helper.join(room_id, "@gracie:test", tok=gracie_token)
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name="m.status",
                new_value='{"text": "Holiday"}',
            )
        )
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@roger:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=4,
                    user_id="@gracie:test",
                    action="joined_room",
                    affected_fields=None,
                ),
                ProfileUpdate(
                    stream_id=5,
                    user_id=self.frank.to_string(),
                    action="update",
                    affected_fields=frozenset({"m.status"}),
                ),
            ],
        )
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@millie:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=5,
                    user_id=self.frank.to_string(),
                    action="update",
                    affected_fields=frozenset({"m.status"}),
                ),
            ],
        )

        # Make frank leave room and verify only the "left room" + gracies join exists
        # for roger
        self.helper.leave(room_id, self.frank.to_string(), tok=self.frank_token)
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@roger:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=4,
                    user_id="@gracie:test",
                    action="joined_room",
                    affected_fields=None,
                ),
                ProfileUpdate(
                    stream_id=6,
                    user_id=self.frank.to_string(),
                    action="left_room",
                    affected_fields=None,
                ),
            ],
        )
        # Make gracie leave room and verify only the "left room"'s
        self.helper.leave(room_id, "@gracie:test", tok=gracie_token)
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@roger:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=6,
                    user_id=self.frank.to_string(),
                    action="left_room",
                    affected_fields=None,
                ),
                ProfileUpdate(
                    stream_id=9,
                    user_id="@gracie:test",
                    action="left_room",
                    affected_fields=None,
                ),
            ],
        )

        # Sanity check we didn't clear any rows for millie
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id="@millie:test",
                field_names={"m.status"},
            )
        )
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=5,
                    user_id=self.frank.to_string(),
                    action="update",
                    affected_fields=frozenset({"m.status"}),
                ),
            ],
        )

    @override_config({"include_profile_updates_in_sync": True})
    def test_left_room_event_if_we_leave_the_last_shared_room(
        self,
    ) -> None:
        """Test that when we leave a room, we get profile update rows with a "left room"
        action for users we no longer share a room with.
        """
        self.register_user("roger", "password")
        roger_token = self.login("roger", "password")
        room_id = self.helper.create_room_as(
            room_creator=self.frank.to_string(),
            tok=self.frank_token,
        )
        self.helper.join(room_id, "@roger:test", tok=roger_token)

        # Make us leave the room
        self.helper.leave(room_id, self.frank.to_string(), tok=self.frank_token)
        per_user_updates = self.get_success(
            self.store.get_profile_updates_for_user_and_fields(
                from_id=0,
                to_id=10,
                user_id=self.frank.to_string(),
                field_names={"m.status"},
            )
        )
        # We're no longer in any rooms with roger, and the profile update stream
        # should have an update regarding that.
        self.assertEqual(
            per_user_updates,
            [
                ProfileUpdate(
                    stream_id=4,
                    user_id="@roger:test",
                    action="left_room",
                    affected_fields=None,
                ),
            ],
        )

    @parameterized.expand(
        [
            ["displayname", "Frank"],
            ["avatar_url", "mxc://foobar"],
            ["m.status", '{"text": "Holiday", "emoji": "🏖"}'],
        ]
    )
    @override_config({"include_profile_updates_in_sync": True})
    def test_update_profile_notifies_notifier_on_set_field(
        self,
        field_name: str,
        new_value: str,
    ) -> None:
        """Test that profile updates wake up the profile updates stream on profile
        field updates, if `include_profile_updates_in_sync` is enabled."""
        self.helper.create_room_as(
            room_creator=self.frank.to_string(),
            tok=self.frank_token,
        )
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value=new_value,
            )
        )
        calls_found = [
            call
            for call in self.on_new_event.mock_calls
            if call.args[0] == StreamKeyType.PROFILE_UPDATES
        ]
        self.assertEqual(len(calls_found), 1)

    def test_background_update_room_membership_on_set_displayname(self) -> None:
        """Test that `set_displayname` returns immediately and that room membership updates are still done in background."""

        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )

        room_id = self.helper.create_room_as(
            self.frank.to_string(), tok=self.frank_token
        )

        original_update_membership = self.hs.get_room_member_handler().update_membership

        async def slow_update_membership(*args: Any, **kwargs: Any) -> tuple[str, int]:
            await self.clock.sleep(Duration(milliseconds=10))
            return await original_update_membership(*args, **kwargs)

        with patch.object(
            self.hs.get_room_member_handler(),
            "update_membership",
            side_effect=slow_update_membership,
        ):
            state_tuple = (EventTypes.Member, self.frank.to_string())
            self.get_success(
                self.handler.set_field(
                    target_user=self.frank,
                    requester=synapse.types.create_requester(self.frank),
                    field_name=ProfileFields.DISPLAYNAME,
                    new_value="Frank Jr.",
                )
            )

            membership = self.get_success(
                self.storage_controllers.state.get_current_state(
                    room_id, StateFilter.from_types([state_tuple])
                )
            )
            self.assertEqual(membership[state_tuple].content["displayname"], "Frank")

            # Let's be sure we are over the delay introduced by slow_update_membership
            self.reactor.advance(Duration(milliseconds=20).as_secs())

            membership = self.get_success(
                self.storage_controllers.state.get_current_state(
                    room_id, StateFilter.from_types([state_tuple])
                )
            )
            self.assertEqual(
                membership[state_tuple].content["displayname"], "Frank Jr."
            )

    def test_background_update_room_membership_resume_after_restart(self) -> None:
        """Test that room membership updates triggered by changing the avatar or the display name are resumed after a restart."""

        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )

        room_id_1 = self.helper.create_room_as(
            self.frank.to_string(), tok=self.frank_token
        )

        room_id_2 = self.helper.create_room_as(
            self.frank.to_string(), tok=self.frank_token
        )

        # Ensure `room_id_1` comes before `room_id_2` alphabetically
        if room_id_1 > room_id_2:
            room_id_1, room_id_2 = room_id_2, room_id_1

        original_update_membership = self.hs.get_room_member_handler().update_membership

        room_1_updated = False

        async def potentially_slow_update_membership(
            *args: Any, **kwargs: Any
        ) -> tuple[str, int]:
            if args[2] == room_id_2:
                await self.clock.sleep(Duration(milliseconds=10))
            if args[2] == room_id_1:
                nonlocal room_1_updated
                room_1_updated = True
            return await original_update_membership(*args, **kwargs)

        with patch.object(
            self.hs.get_room_member_handler(),
            "update_membership",
            side_effect=potentially_slow_update_membership,
        ):
            state_tuple = (EventTypes.Member, self.frank.to_string())
            self.get_success(
                self.handler.set_field(
                    target_user=self.frank,
                    requester=synapse.types.create_requester(self.frank),
                    field_name=ProfileFields.DISPLAYNAME,
                    new_value="Frank Jr.",
                )
            )

            # Check that the displayname is updated immediately for the first room
            membership = self.get_success(
                self.storage_controllers.state.get_current_state(
                    room_id_1, StateFilter.from_types([state_tuple])
                )
            )
            self.assertEqual(
                membership[state_tuple].content["displayname"], "Frank Jr."
            )

            # Simulate a synapse restart by emptying the list of running tasks
            # and canceling the deferred
            _, deferred = self.task_scheduler._running_tasks.popitem()
            deferred.cancel()

            # Let's reset the flag to track whether room 1 was updated after the restart
            room_1_updated = False

            # Let's be sure we are over the delay introduced by slow_update_membership
            # and that the task was not executed as expected
            self.reactor.advance(Duration(milliseconds=20).as_secs())

            membership = self.get_success(
                self.storage_controllers.state.get_current_state(
                    room_id_2, StateFilter.from_types([state_tuple])
                )
            )
            self.assertEqual(membership[state_tuple].content["displayname"], "Frank")

            cancelled_task = self.get_success(
                self.task_scheduler.get_tasks(
                    actions=["update_join_states"], statuses=[TaskStatus.CANCELLED]
                )
            )[0]

            self.get_success(
                self.task_scheduler.update_task(
                    cancelled_task.id, status=TaskStatus.ACTIVE
                )
            )

            # Wait for the `TaskScheduler.SCHEDULE_INTERVAL`
            self.reactor.advance(Duration(minutes=1).as_secs())
            # Let's be sure we are over the delay introduced by slow_update_membership
            self.reactor.advance(Duration(milliseconds=20).as_secs())

            # Updates should have been resumed from room 2 after the restart
            # so room 1 should not have been updated this time
            self.assertFalse(room_1_updated)

            membership = self.get_success(
                self.storage_controllers.state.get_current_state(
                    room_id_2, StateFilter.from_types([state_tuple])
                )
            )
            self.assertEqual(
                membership[state_tuple].content["displayname"], "Frank Jr."
            )

    @override_config({"enable_set_displayname": False})
    def test_set_my_name_if_disabled(self) -> None:
        # Setting displayname for the first time is allowed
        self.get_success(
            self.store.set_profile_field(
                user_id=self.frank,
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank",
            )
        )

        self.assertEqual(
            (self.get_success(self.store.get_profile_displayname(self.frank))),
            "Frank",
        )

        # Setting displayname a second time is forbidden
        f = self.get_failure(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank Jr.",
            ),
            SynapseError,
        )
        self.assertEqual(f.value.code, 403)
        self.assertEqual(f.value.errcode, Codes.FORBIDDEN)

    def test_set_my_name_noauth(self) -> None:
        self.get_failure(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.bob),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Frank Jr.",
            ),
            AuthError,
        )

    def test_get_other_name(self) -> None:
        self.mock_federation.make_query.return_value = {"displayname": "Alice"}

        displayname = self.get_success(self.handler.get_displayname(self.alice))

        self.assertEqual(displayname, "Alice")
        self.mock_federation.make_query.assert_called_with(
            destination="remote",
            query_type="profile",
            args={"user_id": "@alice:remote", "field": "displayname"},
            ignore_backoff=True,
        )

    def test_incoming_fed_query(self) -> None:
        self.get_success(
            self.store.create_profile(UserID.from_string("@caroline:test"))
        )
        self.get_success(
            self.handler.set_field(
                target_user=UserID.from_string("@caroline:test"),
                requester=synapse.types.create_requester("@caroline:test"),
                field_name=ProfileFields.DISPLAYNAME,
                new_value="Caroline",
            )
        )

        response = self.get_success(
            self.query_handlers["profile"](
                {
                    "user_id": "@caroline:test",
                    "field": "displayname",
                    "origin": "servername.tld",
                }
            )
        )

        self.assertEqual({"displayname": "Caroline"}, response)

    def test_get_my_avatar(self) -> None:
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.AVATAR_URL,
                new_value="http://my.server/me.png",
            )
        )
        avatar_url = self.get_success(self.handler.get_avatar_url(self.frank))

        self.assertEqual("http://my.server/me.png", avatar_url)

    def test_get_profile_empty_displayname(self) -> None:
        self.get_success(
            self.store.set_profile_field(
                user_id=self.frank,
                field_name=ProfileFields.DISPLAYNAME,
                new_value=None,
            )
        )
        self.get_success(
            self.store.set_profile_field(
                user_id=self.frank,
                field_name=ProfileFields.AVATAR_URL,
                new_value="http://my.server/me.png",
            )
        )

        profile = self.get_success(self.handler.get_profile(self.frank.to_string()))

        self.assertEqual("http://my.server/me.png", profile["avatar_url"])

    def test_set_my_avatar(self) -> None:
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.AVATAR_URL,
                new_value="http://my.server/pic.gif",
            )
        )

        self.assertEqual(
            (self.get_success(self.store.get_profile_avatar_url(self.frank))),
            "http://my.server/pic.gif",
        )

        # Set avatar again
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.AVATAR_URL,
                new_value="http://my.server/me.png",
            )
        )

        self.assertEqual(
            (self.get_success(self.store.get_profile_avatar_url(self.frank))),
            "http://my.server/me.png",
        )

        # Set avatar to an empty string
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.AVATAR_URL,
                new_value="",
            )
        )

        self.assertIsNone(
            (self.get_success(self.store.get_profile_avatar_url(self.frank))),
        )

    @override_config({"enable_set_avatar_url": False})
    def test_set_my_avatar_if_disabled(self) -> None:
        # Setting displayname for the first time is allowed
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.AVATAR_URL,
                new_value="http://my.server/me.png",
            )
        )

        self.assertEqual(
            (self.get_success(self.store.get_profile_avatar_url(self.frank))),
            "http://my.server/me.png",
        )

        # Set avatar a second time is forbidden
        f = self.get_failure(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=ProfileFields.AVATAR_URL,
                new_value="http://my.server/pic.gif",
            ),
            SynapseError,
        )
        self.assertEqual(f.value.code, 403)
        self.assertEqual(f.value.errcode, Codes.FORBIDDEN)

    def test_avatar_constraints_no_config(self) -> None:
        """Tests that the method to check an avatar against configured constraints skips
        all of its check if no constraint is configured.
        """
        # The first check that's done by this method is whether the file exists; if we
        # don't get an error on a non-existing file then it means all of the checks were
        # successfully skipped.
        res = self.get_success(
            self.handler.check_avatar_size_and_mime_type("mxc://test/unknown_file")
        )
        self.assertTrue(res)

    @unittest.override_config({"max_avatar_size": 50})
    def test_avatar_constraints_allow_empty_avatar_url(self) -> None:
        """An empty avatar is always permitted."""
        res = self.get_success(self.handler.check_avatar_size_and_mime_type(""))
        self.assertTrue(res)

    @unittest.override_config({"max_avatar_size": 50})
    def test_avatar_constraints_missing(self) -> None:
        """Tests that an avatar isn't allowed if the file at the given MXC URI couldn't
        be found.
        """
        res = self.get_success(
            self.handler.check_avatar_size_and_mime_type("mxc://test/unknown_file")
        )
        self.assertFalse(res)

    @unittest.override_config({"max_avatar_size": 50})
    def test_avatar_constraints_file_size(self) -> None:
        """Tests that a file that's above the allowed file size is forbidden but one
        that's below it is allowed.
        """
        self._setup_local_files(
            {
                "small": {"size": 40},
                "big": {"size": 60},
            }
        )

        res = self.get_success(
            self.handler.check_avatar_size_and_mime_type("mxc://test/small")
        )
        self.assertTrue(res)

        res = self.get_success(
            self.handler.check_avatar_size_and_mime_type("mxc://test/big")
        )
        self.assertFalse(res)

    @unittest.override_config({"allowed_avatar_mimetypes": ["image/png"]})
    def test_avatar_constraint_mime_type(self) -> None:
        """Tests that a file with an unauthorised MIME type is forbidden but one with
        an authorised content type is allowed.
        """
        self._setup_local_files(
            {
                "good": {"mimetype": "image/png"},
                "bad": {"mimetype": "application/octet-stream"},
            }
        )

        res = self.get_success(
            self.handler.check_avatar_size_and_mime_type("mxc://test/good")
        )
        self.assertTrue(res)

        res = self.get_success(
            self.handler.check_avatar_size_and_mime_type("mxc://test/bad")
        )
        self.assertFalse(res)

    @unittest.override_config(
        {"server_name": "test:8888", "allowed_avatar_mimetypes": ["image/png"]}
    )
    def test_avatar_constraint_on_local_server_with_port(self) -> None:
        """Test that avatar metadata is correctly fetched when the media is on a local
        server and the server has an explicit port.

        (This was previously a bug)
        """
        local_server_name = self.hs.config.server.server_name
        media_id = "local"
        local_mxc = f"mxc://{local_server_name}/{media_id}"

        # mock up the existence of the avatar file
        self._setup_local_files({media_id: {"mimetype": "image/png"}})

        # and now check that check_avatar_size_and_mime_type is happy
        self.assertTrue(
            self.get_success(self.handler.check_avatar_size_and_mime_type(local_mxc))
        )

    @parameterized.expand([("remote",), ("remote:1234",)])
    @unittest.override_config({"allowed_avatar_mimetypes": ["image/png"]})
    def test_check_avatar_on_remote_server(self, remote_server_name: str) -> None:
        """Test that avatar metadata is correctly fetched from a remote server"""
        media_id = "remote"
        remote_mxc = f"mxc://{remote_server_name}/{media_id}"

        # if the media is remote, check_avatar_size_and_mime_type just checks the
        # media cache, so we don't need to instantiate a real remote server. It is
        # sufficient to poke an entry into the db.
        self.get_success(
            self.hs.get_datastores().main.store_cached_remote_media(
                media_id=media_id,
                media_type="image/png",
                media_length=50,
                origin=remote_server_name,
                time_now_ms=self.clock.time_msec(),
                upload_name=None,
                filesystem_id="xyz",
                sha256="abcdefg12345",
            )
        )

        self.assertTrue(
            self.get_success(self.handler.check_avatar_size_and_mime_type(remote_mxc))
        )

    @parameterized.expand(
        [
            "m.status",
            "m.call",
            "org.matrix.msc4426.status",
            "org.matrix.msc4426.call",
        ]
    )
    def test_get_profile_filters_out_msc4426_fields_for_remote_users(
        self, field_name: str
    ) -> None:
        # Set some fields for our local user
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value="value",
            )
        )
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name="some_other_field",
                new_value="value",
            )
        )

        # Mock the remote user lookup
        self.mock_federation.make_query.return_value = {
            field_name: "value",
            "some_other_field": "value",
        }

        # Test our local user
        local_profile = self.get_success(
            self.handler.get_profile(
                user_id=self.frank.to_string(),
            )
        )
        self.assertEqual(
            local_profile,
            {
                "displayname": "1234abcd",
                field_name: "value",
                "some_other_field": "value",
            },
        )

        # Test our remote user
        remote_profile = self.get_success(
            self.handler.get_profile(
                user_id=self.alice.to_string(),
            )
        )
        self.assertEqual(
            remote_profile,
            {
                "some_other_field": "value",
            },
        )

        # Mock the remote user lookup again to only return the filtered field
        self.mock_federation.make_query.return_value = {
            field_name: "value",
        }

        # Ensure empty dictionary
        remote_profile = self.get_success(
            self.handler.get_profile(
                user_id=self.alice.to_string(),
            )
        )
        self.assertEqual(
            remote_profile,
            {},
        )

    @parameterized.expand(
        [
            "m.status",
            "m.call",
            "org.matrix.msc4426.status",
            "org.matrix.msc4426.call",
        ]
    )
    def test_get_profile_field_filters_out_msc4426_fields_for_remote_users(
        self, field_name: str
    ) -> None:
        # Set a field value for our local user
        self.get_success(
            self.handler.set_field(
                target_user=self.frank,
                requester=synapse.types.create_requester(self.frank),
                field_name=field_name,
                new_value="value",
            )
        )

        # No need to mock the remote user query since we shouldn't do one if
        # the field is one that we want to ignore.

        # Test our local user
        field_value = self.get_success(
            self.handler.get_profile_field(
                target_user=self.frank,
                field_name=field_name,
            )
        )
        self.assertEqual(
            field_value,
            "value",
        )

        # Test our remote user
        self.get_failure(
            self.handler.get_profile_field(
                target_user=self.alice,
                field_name=field_name,
            ),
            SynapseError,
        )

    def _setup_local_files(self, names_and_props: dict[str, dict[str, Any]]) -> None:
        """Stores metadata about files in the database.

        Args:
            names_and_props: A dictionary with one entry per file, with the key being the
                file's name, and the value being a dictionary of properties. Supported
                properties are "mimetype" (for the file's type) and "size" (for the
                file's size).
        """
        store = self.hs.get_datastores().main

        for name, props in names_and_props.items():
            self.get_success(
                store.store_local_media(
                    media_id=name,
                    media_type=props.get("mimetype", "image/png"),
                    time_now_ms=self.clock.time_msec(),
                    upload_name=None,
                    media_length=props.get("size", 50),
                    user_id=UserID.from_string("@rin:test"),
                )
            )
