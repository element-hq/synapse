#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2020 The Matrix.org Foundation C.I.C.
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
import time
import urllib.parse
from http import HTTPStatus
from typing import Any, Callable, TypeVar
from unittest.mock import AsyncMock, Mock, patch

import attr
from parameterized import parameterized

from twisted.internet.testing import MemoryReactor

from synapse.api.constants import EventContentFields, EventTypes, Membership
from synapse.api.errors import HttpResponseException
from synapse.api.room_versions import RoomVersion, RoomVersions
from synapse.events import EventBase, make_event_from_dict
from synapse.events.snapshot import EventContext
from synapse.events.utils import strip_event
from synapse.federation.transport.client import SendJoinResponse
from synapse.http.matrixfederationclient import (
    ByteParser,
)
from synapse.http.types import QueryParams
from synapse.rest import admin
from synapse.rest.client import login, room, sync
from synapse.server import HomeServer
from synapse.types import JsonDict, MutableStateMap, StateMap, create_requester
from synapse.types.handlers.sliding_sync import (
    StateValues,
)
from synapse.util.clock import Clock

from tests import unittest
from tests.test_utils import event_injection
from tests.test_utils.event_builders import make_test_event, make_test_pdu_event
from tests.utils import test_timeout

logger = logging.getLogger(__name__)


def required_state_json_to_state_map(required_state: Any) -> StateMap[EventBase]:
    state_map: MutableStateMap[EventBase] = {}

    # Scrutinize JSON values to ensure it's in the expected format
    if isinstance(required_state, list):
        for state_event_dict in required_state:
            # Yell because we're in a test and this is unexpected
            assert isinstance(state_event_dict, dict), (
                "`required_state` should be a list of event dicts"
            )

            event_type = state_event_dict["type"]
            event_state_key = state_event_dict["state_key"]

            # Yell because we're in a test and this is unexpected
            assert isinstance(event_type, str), (
                "Each event in `required_state` should have a string `type`"
            )
            assert isinstance(event_state_key, str), (
                "Each event in `required_state` should have a string `state_key`"
            )

            state_map[(event_type, event_state_key)] = make_test_event(state_event_dict)
    else:
        # Yell because we're in a test and this is unexpected
        raise AssertionError("`required_state` should be a list of event dicts")

    return state_map


@attr.s(slots=True, auto_attribs=True)
class RemoteRoomJoinResult:
    remote_room_id: str
    room_version: RoomVersion
    remote_room_creator_user_id: str
    local_user1_id: str
    local_user1_tok: str
    state_map: StateMap[EventBase]


class OutOfBandMembershipTests(unittest.FederatingHomeserverTestCase):
    """
    Tests to make sure that interactions with out-of-band membership (outliers) works as
    expected.

     - invites received over federation, before we join the room
     - *rejections* for said invites

    See the "Out-of-band membership events" section in
    `docs/development/room-dag-concepts.md` for more information.
    """

    servlets = [
        admin.register_servlets,
        room.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    sync_endpoint = "/_matrix/client/unstable/org.matrix.simplified_msc3575/sync"

    def default_config(self) -> JsonDict:
        conf = super().default_config()
        # Federation sending is disabled by default in the test environment
        # so we need to enable it like this.
        conf["federation_sender_instances"] = ["master"]

        return conf

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.federation_http_client = Mock(
            # The problem with using `spec=MatrixFederationHttpClient` here is that it
            # requires everything to be mocked which is a lot of work that I don't want
            # to do when the code only uses a few methods (`get_json` and `put_json`).
        )
        return self.setup_test_homeserver(
            federation_http_client=self.federation_http_client
        )

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)

        self.store = self.hs.get_datastores().main
        self.storage_controllers = hs.get_storage_controllers()

    def do_sync(
        self, sync_body: JsonDict, *, since: str | None = None, tok: str
    ) -> tuple[JsonDict, str]:
        """Do a sliding sync request with given body.

        Asserts the request was successful.

        Attributes:
            sync_body: The full request body to use
            since: Optional since token
            tok: Access token to use

        Returns:
            A tuple of the response body and the `pos` field.
        """

        sync_path = self.sync_endpoint
        if since:
            sync_path += f"?pos={since}"

        channel = self.make_request(
            method="POST",
            path=sync_path,
            content=sync_body,
            access_token=tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)

        return channel.json_body, channel.json_body["pos"]

    def _invite_local_user_to_remote_room_and_join(self) -> RemoteRoomJoinResult:
        """
        Helper to reproduce this scenario:

         1. The remote user invites our local user to a room on their remote server (which
        creates an out-of-band invite membership for user1 on our local server).
         2. The local user notices the invite from `/sync`.
         3. The local user joins the room.
         4. The local user can see that they are now joined to the room from `/sync`.
        """

        # Create a local user
        local_user1_id = self.register_user("user1", "pass")
        local_user1_tok = self.login(local_user1_id, "pass")

        # Create a remote room
        room_creator_user_id = f"@remote-user:{self.OTHER_SERVER_NAME}"
        room_version = self.hs.config.server.default_room_version

        room_create_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "sender": room_creator_user_id,
                    "depth": 1,
                    "origin_server_ts": 1,
                    "type": EventTypes.Create,
                    "state_key": "",
                    "content": {
                        EventContentFields.ROOM_VERSION: room_version.identifier,
                    },
                    "auth_events": [],
                    "prev_events": [],
                }
            ),
            room_version=room_version,
        )

        remote_room_id = room_create_event.room_id

        creator_membership_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": remote_room_id,
                    "sender": room_creator_user_id,
                    "depth": 2,
                    "origin_server_ts": 2,
                    "type": EventTypes.Member,
                    "state_key": room_creator_user_id,
                    "content": {"membership": Membership.JOIN},
                    "auth_events": [],
                    "prev_events": [room_create_event.event_id],
                }
            ),
            room_version=room_version,
        )

        # From the remote homeserver, invite user1 on the local homserver
        user1_invite_membership_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": remote_room_id,
                    "sender": room_creator_user_id,
                    "depth": 3,
                    "origin_server_ts": 3,
                    "type": EventTypes.Member,
                    "state_key": local_user1_id,
                    "content": {"membership": Membership.INVITE},
                    "auth_events": [
                        creator_membership_event.event_id,
                    ],
                    "prev_events": [creator_membership_event.event_id],
                }
            ),
            room_version=room_version,
        )
        channel = self.make_signed_federation_request(
            "PUT",
            f"/_matrix/federation/v2/invite/{remote_room_id}/{user1_invite_membership_event.event_id}",
            content={
                "event": user1_invite_membership_event.get_dict(),
                "invite_room_state": [
                    strip_event(room_create_event),
                ],
                "room_version": room_version.identifier,
            },
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        sync_body = {
            "lists": {
                "foo-list": {
                    "ranges": [[0, 1]],
                    "required_state": [(EventTypes.Member, StateValues.WILDCARD)],
                    "timeline_limit": 0,
                }
            }
        }

        # Sync until the local user1 can see the invite
        with test_timeout(
            3,
            "Unable to find user1's invite event in the room",
        ):
            while True:
                response_body, _ = self.do_sync(sync_body, tok=local_user1_tok)
                if (
                    remote_room_id in response_body["rooms"].keys()
                    # If they have `invite_state` for the room, they are invited
                    and len(
                        response_body["rooms"][remote_room_id].get("invite_state", [])
                    )
                    > 0
                ):
                    break

                # Prevent tight-looping to allow the `test_timeout` to work
                time.sleep(0.1)

        user1_join_membership_event_template = make_test_event(
            {
                "room_id": remote_room_id,
                "sender": local_user1_id,
                "depth": 4,
                "origin_server_ts": 4,
                "type": EventTypes.Member,
                "state_key": local_user1_id,
                "content": {"membership": Membership.JOIN},
                "auth_events": [
                    user1_invite_membership_event.event_id,
                ],
                "prev_events": [user1_invite_membership_event.event_id],
            },
            room_version=room_version,
        )

        T = TypeVar("T")

        # Mock the remote homeserver responding to our HTTP requests
        #
        # We're going to mock the following endpoints so that user1 can join the remote room:
        # - GET /_matrix/federation/v1/make_join/{room_id}/{user_id}
        # - PUT /_matrix/federation/v2/send_join/{room_id}/{user_id}
        #
        async def get_json(
            destination: str,
            path: str,
            args: QueryParams | None = None,
            retry_on_dns_fail: bool = True,
            timeout: int | None = None,
            ignore_backoff: bool = False,
            try_trailing_slash_on_400: bool = False,
            parser: ByteParser[T] | None = None,
        ) -> JsonDict | T:
            if (
                path
                == f"/_matrix/federation/v1/make_join/{urllib.parse.quote_plus(remote_room_id)}/{urllib.parse.quote_plus(local_user1_id)}"
            ):
                return {
                    "event": user1_join_membership_event_template.get_pdu_json(),
                    "room_version": room_version.identifier,
                }

            raise NotImplementedError(
                "We have not mocked a response for `get_json(...)` for the following endpoint yet: "
                + f"{destination}{path}"
            )

        self.federation_http_client.get_json.side_effect = get_json

        # PDU's that hs1 sent to hs2
        collected_pdus_from_hs1_federation_send: set[str] = set()

        async def put_json(
            destination: str,
            path: str,
            args: QueryParams | None = None,
            data: JsonDict | None = None,
            json_data_callback: Callable[[], JsonDict] | None = None,
            long_retries: bool = False,
            timeout: int | None = None,
            ignore_backoff: bool = False,
            backoff_on_404: bool = False,
            try_trailing_slash_on_400: bool = False,
            parser: ByteParser[T] | None = None,
            backoff_on_all_error_codes: bool = False,
        ) -> JsonDict | T | SendJoinResponse:
            if (
                path.startswith(
                    f"/_matrix/federation/v2/send_join/{urllib.parse.quote_plus(remote_room_id)}/"
                )
                and data is not None
                and data.get("type") == EventTypes.Member
                and data.get("state_key") == local_user1_id
                # We're assuming this is a `ByteParser[SendJoinResponse]`
                and parser is not None
            ):
                # As the remote server, we need to sign the event before sending it back
                user1_join_membership_event_signed = make_test_event(
                    self.add_hashes_and_signatures_from_other_server(data),
                    room_version=room_version,
                )

                # Since they passed in a `parser`, we need to return the type that
                # they're expecting instead of just a `JsonDict`
                return SendJoinResponse(
                    auth_events=[
                        room_create_event,
                        user1_invite_membership_event,
                    ],
                    state=[
                        room_create_event,
                        creator_membership_event,
                        user1_invite_membership_event,
                    ],
                    event_dict=user1_join_membership_event_signed.get_pdu_json(),
                    event=user1_join_membership_event_signed,
                    members_omitted=False,
                    servers_in_room=[
                        self.OTHER_SERVER_NAME,
                    ],
                )

            if path.startswith("/_matrix/federation/v1/send/") and data is not None:
                for pdu in data.get("pdus", []):
                    event = make_test_pdu_event(pdu, room_version)
                    collected_pdus_from_hs1_federation_send.add(event.event_id)

                # Just acknowledge everything hs1 is trying to send hs2
                return {
                    make_test_pdu_event(pdu, room_version).event_id: {}
                    for pdu in data.get("pdus", [])
                }

            raise NotImplementedError(
                "We have not mocked a response for `put_json(...)` for the following endpoint yet: "
                + f"{destination}{path} with the following body data: {data}"
            )

        self.federation_http_client.put_json.side_effect = put_json

        # User1 joins the room
        self.helper.join(remote_room_id, local_user1_id, tok=local_user1_tok)

        # Reset the mocks now that user1 has joined the room
        self.federation_http_client.get_json.side_effect = None
        self.federation_http_client.put_json.side_effect = None

        # Sync until the local user1 can see that they are now joined to the room
        with test_timeout(
            3,
            "Unable to find user1's join event in the room",
        ):
            while True:
                response_body, _ = self.do_sync(sync_body, tok=local_user1_tok)
                if remote_room_id in response_body["rooms"].keys():
                    required_state_map = required_state_json_to_state_map(
                        response_body["rooms"][remote_room_id]["required_state"]
                    )
                    if (
                        required_state_map.get((EventTypes.Member, local_user1_id))
                        is not None
                    ):
                        break

                # Prevent tight-looping to allow the `test_timeout` to work
                time.sleep(0.1)

        # Nothing needs to be sent from hs1 to hs2 since we already let the other
        # homeserver know by doing the `/make_join` and `/send_join` dance.
        self.assertIncludes(
            collected_pdus_from_hs1_federation_send,
            set(),
            exact=True,
            message="Didn't expect any events to be sent from hs1 over federation to hs2",
        )

        return RemoteRoomJoinResult(
            remote_room_id=remote_room_id,
            room_version=room_version,
            remote_room_creator_user_id=room_creator_user_id,
            local_user1_id=local_user1_id,
            local_user1_tok=local_user1_tok,
            state_map=self.get_success(
                self.storage_controllers.state.get_current_state(remote_room_id)
            ),
        )

    def _receive_out_of_band_invite(self) -> tuple[str, str, EventBase, EventBase]:
        """
        Have a remote user invite a new local user to a room on the remote server,
        which our server is not in.

        Returns:
            The local user ID, their access token, the room creator's membership
            event and the invite event.
        """
        local_user1_id = self.register_user("user1", "pass")
        local_user1_tok = self.login("user1", "pass")

        room_creator_user_id = f"@remote-user:{self.OTHER_SERVER_NAME}"
        room_version = self.hs.config.server.default_room_version

        room_create_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "sender": room_creator_user_id,
                    "depth": 1,
                    "origin_server_ts": 1,
                    "type": EventTypes.Create,
                    "state_key": "",
                    "content": {
                        EventContentFields.ROOM_VERSION: room_version.identifier,
                    },
                    "auth_events": [],
                    "prev_events": [],
                }
            ),
            room_version=room_version,
        )
        remote_room_id = room_create_event.room_id

        creator_membership_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": remote_room_id,
                    "sender": room_creator_user_id,
                    "depth": 2,
                    "origin_server_ts": 2,
                    "type": EventTypes.Member,
                    "state_key": room_creator_user_id,
                    "content": {"membership": Membership.JOIN},
                    "auth_events": [],
                    "prev_events": [room_create_event.event_id],
                }
            ),
            room_version=room_version,
        )

        user1_invite_membership_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": remote_room_id,
                    "sender": room_creator_user_id,
                    "depth": 3,
                    "origin_server_ts": 3,
                    "type": EventTypes.Member,
                    "state_key": local_user1_id,
                    "content": {"membership": Membership.INVITE},
                    "auth_events": [creator_membership_event.event_id],
                    "prev_events": [creator_membership_event.event_id],
                }
            ),
            room_version=room_version,
        )
        channel = self.make_signed_federation_request(
            "PUT",
            f"/_matrix/federation/v2/invite/{remote_room_id}/{user1_invite_membership_event.event_id}",
            content={
                "event": user1_invite_membership_event.get_dict(),
                "invite_room_state": [strip_event(room_create_event)],
                "room_version": room_version.identifier,
            },
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        return (
            local_user1_id,
            local_user1_tok,
            creator_membership_event,
            user1_invite_membership_event,
        )

    def _send_end_of_out_of_band_invite(
        self,
        sender: str,
        creator_membership_event: EventBase,
        invite_event: EventBase,
        membership: str = Membership.BAN,
        extra_content: JsonDict | None = None,
        auth_event_ids: list[str] | None = None,
    ) -> EventBase:
        """
        Send, over federation, a leave or ban of the target of `invite_event`.

        Args:
            auth_event_ids: The event's auth events, and its last entry its prev
                event. Defaults to the creator's membership and the invite.

        Returns:
            The leave or ban event.
        """
        if auth_event_ids is None:
            auth_event_ids = [creator_membership_event.event_id, invite_event.event_id]
        end_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": invite_event.room_id,
                    "sender": sender,
                    "depth": 4,
                    "origin_server_ts": 4,
                    "type": EventTypes.Member,
                    "state_key": invite_event.state_key,
                    "content": {"membership": membership, **(extra_content or {})},
                    "auth_events": auth_event_ids,
                    "prev_events": auth_event_ids[-1:],
                }
            ),
            room_version=self.hs.config.server.default_room_version,
        )
        channel = self.make_signed_federation_request(
            "PUT",
            "/_matrix/federation/v1/send/txn",
            {"pdus": [end_event.get_pdu_json()]},
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        return end_event

    @parameterized.expand([("kick", Membership.LEAVE), ("ban", Membership.BAN)])
    def test_end_of_out_of_band_invite_from_inviter(
        self, _test_description: str, end_membership: str
    ) -> None:
        """
        Test to make sure that a kick or ban sent by the inviter, while our server is
        not in the room, replaces the local user's out-of-band invite.
        """
        local_user1_id, _, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )

        end_event = self._send_end_of_out_of_band_invite(
            invite_event.sender,
            creator_membership_event,
            invite_event,
            membership=end_membership,
        )

        membership, membership_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        self.assertEqual(membership, end_membership)
        self.assertEqual(membership_event_id, end_event.event_id)

    @parameterized.expand(
        [
            ("same server as the inviter", "other.example.com"),
            ("other server", "third.example.com"),
        ]
    )
    def test_ban_of_out_of_band_invite_from_other_user_ignored(
        self, _test_description: str, sender_server_name: str
    ) -> None:
        """
        Test to make sure that a ban sent by a user other than the inviter leaves the
        local user's out-of-band invite in place.
        """
        local_user1_id, _, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )

        # Only the other server's signing key is known, so accept any signature
        # to let the ban reach the out-of-band membership check.
        async def approve_all_signature_checking(
            room_version: RoomVersion,
            pdu: EventBase,
            record_failure_callback: Any = None,
        ) -> EventBase:
            return pdu

        self.hs.get_federation_server()._check_sigs_and_hash = (  # type: ignore[method-assign]
            approve_all_signature_checking
        )

        self._send_end_of_out_of_band_invite(
            f"@moderator:{sender_server_name}", creator_membership_event, invite_event
        )

        membership, membership_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        self.assertEqual(membership, Membership.INVITE)
        self.assertEqual(membership_event_id, invite_event.event_id)

    def test_ban_without_invite_reference_ignored(self) -> None:
        """
        Test to make sure that a ban from the inviter that does not have the invite
        in its auth events leaves the local user's out-of-band invite in place.
        """
        local_user1_id, _, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )

        self._send_end_of_out_of_band_invite(
            invite_event.sender,
            creator_membership_event,
            invite_event,
            auth_event_ids=[creator_membership_event.event_id],
        )

        membership, membership_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        self.assertEqual(membership, Membership.INVITE)
        self.assertEqual(membership_event_id, invite_event.event_id)

    def test_ban_after_rejected_invite_ignored(self) -> None:
        """
        Test to make sure that a ban from the inviter that references the local
        user's rejection of their out-of-band invite does not replace the rejection:
        only an invite can be ended out of band.
        """
        local_user1_id, local_user1_tok, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{invite_event.room_id}/leave",
            {},
            access_token=local_user1_tok,
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        _, leave_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        assert leave_event_id is not None

        self._send_end_of_out_of_band_invite(
            invite_event.sender,
            creator_membership_event,
            invite_event,
            auth_event_ids=[creator_membership_event.event_id, leave_event_id],
        )

        membership, membership_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        self.assertEqual(membership, Membership.LEAVE)
        self.assertEqual(membership_event_id, leave_event_id)

    def test_leave_after_ban_of_out_of_band_invite(self) -> None:
        """
        Test to make sure that a local user who was banned while invited, in a room
        our server is not in, cannot leave the room.
        """
        # The local user is invited, then banned by the inviter. Our server holds
        # both events as outliers and has no other event of the room.
        local_user1_id, local_user1_tok, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )
        ban_event = self._send_end_of_out_of_band_invite(
            creator_membership_event.sender, creator_membership_event, invite_event
        )

        # The client may still show the invite and try to reject it. There is no
        # event to build a leave on, and a banned user cannot leave.
        channel = self.make_request(
            "POST",
            f"/_matrix/client/v3/rooms/{invite_event.room_id}/leave",
            content={},
            access_token=local_user1_tok,
        )
        self.assertEqual(channel.code, HTTPStatus.FORBIDDEN, channel.json_body)

        # The user is still banned.
        membership, membership_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        self.assertEqual(membership, Membership.BAN)
        self.assertEqual(membership_event_id, ban_event.event_id)

    def test_ban_of_out_of_band_invite_in_sliding_sync(self) -> None:
        """
        Test to make sure that an incremental sliding sync returns the ban that
        replaced the local user's out-of-band invite.
        """
        local_user1_id, local_user1_tok, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )
        sync_body = {
            "lists": {
                "foo-list": {
                    "ranges": [[0, 1]],
                    "required_state": [(EventTypes.Member, StateValues.ME)],
                    "timeline_limit": 1,
                }
            }
        }
        _, from_token = self.do_sync(sync_body, tok=local_user1_tok)

        ban_event = self._send_end_of_out_of_band_invite(
            invite_event.sender, creator_membership_event, invite_event
        )

        response_body, _ = self.do_sync(
            sync_body, since=from_token, tok=local_user1_tok
        )
        self.assertIncludes(
            set(response_body["rooms"].keys()), {invite_event.room_id}, exact=True
        )
        required_state_map = required_state_json_to_state_map(
            response_body["rooms"][invite_event.room_id]["required_state"]
        )
        self.assertEqual(
            required_state_map[(EventTypes.Member, local_user1_id)].event_id,
            ban_event.event_id,
        )

    @unittest.override_config({"experimental_features": {"msc4293_enabled": True}})
    def test_ban_of_out_of_band_invite_with_msc4293_redact_events(self) -> None:
        """
        Test to make sure that a ban asking for the local user's events to be
        redacted (MSC4293) is handled, although we have no room state to check the
        sender's power level against.
        """
        local_user1_id, _, creator_membership_event, invite_event = (
            self._receive_out_of_band_invite()
        )

        notifier = self.hs.get_notifier()
        on_new_room_events = Mock(side_effect=notifier.on_new_room_events)
        notifier.on_new_room_events = on_new_room_events  # type: ignore[method-assign]

        ban_event = self._send_end_of_out_of_band_invite(
            invite_event.sender,
            creator_membership_event,
            invite_event,
            extra_content={"org.matrix.msc4293.redact_events": True},
        )

        membership, _ = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                local_user1_id, invite_event.room_id
            )
        )
        self.assertEqual(membership, Membership.BAN)
        # The local user's clients are told about the ban.
        notified_event_ids = {
            event.event_id
            for call in on_new_room_events.call_args_list
            for event, _ in call.args[0]
        }
        self.assertIn(ban_event.event_id, notified_event_ids)

    def test_can_join_from_out_of_band_invite(self) -> None:
        """
        Test to make sure that we can join a room that we were invited to over
        federation; even if our server has never participated in the room before.
        """
        self._invite_local_user_to_remote_room_and_join()

    @parameterized.expand(
        [("accept invite", Membership.JOIN), ("reject invite", Membership.LEAVE)]
    )
    def test_can_x_from_out_of_band_invite_after_we_are_already_participating_in_the_room(
        self, _test_description: str, membership_action: str
    ) -> None:
        """
        Test to make sure that we can do either a) join the room (accept the invite) or
        b) reject the invite after being invited to over federation; even if we are
        already participating in the room.

        This is a regression test to make sure we stress the scenario where even though
        we are already participating in the room, local users can still react to invites
        regardless of whether the remote server has told us about the invite event (via
        a federation `/send` transaction) and we have de-outliered the invite event.
        Previously, we would mistakenly throw an error saying the user wasn't in the
        room when they tried to join or reject the invite.
        """
        remote_room_join_result = self._invite_local_user_to_remote_room_and_join()
        remote_room_id = remote_room_join_result.remote_room_id
        room_version = remote_room_join_result.room_version

        # Create another local user
        local_user2_id = self.register_user("user2", "pass")
        local_user2_tok = self.login(local_user2_id, "pass")

        T = TypeVar("T")

        # PDU's that hs1 sent to hs2
        collected_pdus_from_hs1_federation_send: set[str] = set()

        async def put_json(
            destination: str,
            path: str,
            args: QueryParams | None = None,
            data: JsonDict | None = None,
            json_data_callback: Callable[[], JsonDict] | None = None,
            long_retries: bool = False,
            timeout: int | None = None,
            ignore_backoff: bool = False,
            backoff_on_404: bool = False,
            try_trailing_slash_on_400: bool = False,
            parser: ByteParser[T] | None = None,
            backoff_on_all_error_codes: bool = False,
        ) -> JsonDict | T:
            if path.startswith("/_matrix/federation/v1/send/") and data is not None:
                for pdu in data.get("pdus", []):
                    event = make_test_pdu_event(pdu, room_version)
                    collected_pdus_from_hs1_federation_send.add(event.event_id)

                # Just acknowledge everything hs1 is trying to send hs2
                return {
                    make_test_pdu_event(pdu, room_version).event_id: {}
                    for pdu in data.get("pdus", [])
                }

            raise NotImplementedError(
                "We have not mocked a response for `put_json(...)` for the following endpoint yet: "
                + f"{destination}{path} with the following body data: {data}"
            )

        self.federation_http_client.put_json.side_effect = put_json

        # From the remote homeserver, invite user2 on the local homserver
        user2_invite_membership_event = make_test_event(
            self.add_hashes_and_signatures_from_other_server(
                {
                    "room_id": remote_room_id,
                    "sender": remote_room_join_result.remote_room_creator_user_id,
                    "depth": 5,
                    "origin_server_ts": 5,
                    "type": EventTypes.Member,
                    "state_key": local_user2_id,
                    "content": {"membership": Membership.INVITE},
                    "auth_events": [
                        remote_room_join_result.state_map[
                            (
                                EventTypes.Member,
                                remote_room_join_result.remote_room_creator_user_id,
                            )
                        ].event_id,
                    ],
                    "prev_events": [
                        remote_room_join_result.state_map[
                            (EventTypes.Member, remote_room_join_result.local_user1_id)
                        ].event_id
                    ],
                }
            ),
            room_version=room_version,
        )
        channel = self.make_signed_federation_request(
            "PUT",
            f"/_matrix/federation/v2/invite/{remote_room_id}/{user2_invite_membership_event.event_id}",
            content={
                "event": user2_invite_membership_event.get_dict(),
                "invite_room_state": [
                    strip_event(
                        remote_room_join_result.state_map[(EventTypes.Create, "")]
                    ),
                ],
                "room_version": room_version.identifier,
            },
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        sync_body = {
            "lists": {
                "foo-list": {
                    "ranges": [[0, 1]],
                    "required_state": [(EventTypes.Member, StateValues.WILDCARD)],
                    "timeline_limit": 0,
                }
            }
        }

        # Sync until the local user2 can see the invite
        with test_timeout(
            3,
            "Unable to find user2's invite event in the room",
        ):
            while True:
                response_body, _ = self.do_sync(sync_body, tok=local_user2_tok)
                if (
                    remote_room_id in response_body["rooms"].keys()
                    # If they have `invite_state` for the room, they are invited
                    and len(
                        response_body["rooms"][remote_room_id].get("invite_state", [])
                    )
                    > 0
                ):
                    break

                # Prevent tight-looping to allow the `test_timeout` to work
                time.sleep(0.1)

        if membership_action == Membership.JOIN:
            # User2 joins the room
            join_event = self.helper.join(
                remote_room_join_result.remote_room_id,
                local_user2_id,
                tok=local_user2_tok,
            )
            expected_pdu_event_id = join_event["event_id"]
        elif membership_action == Membership.LEAVE:
            # User2 rejects the invite
            leave_event = self.helper.leave(
                remote_room_join_result.remote_room_id,
                local_user2_id,
                tok=local_user2_tok,
            )
            expected_pdu_event_id = leave_event["event_id"]
        else:
            raise NotImplementedError(
                "This test does not support this membership action yet"
            )

        # Sync until the local user2 can see their new membership in the room
        with test_timeout(
            3,
            "Unable to find user2's new membership event in the room",
        ):
            while True:
                response_body, _ = self.do_sync(sync_body, tok=local_user2_tok)
                if membership_action == Membership.JOIN:
                    if remote_room_id in response_body["rooms"].keys():
                        required_state_map = required_state_json_to_state_map(
                            response_body["rooms"][remote_room_id]["required_state"]
                        )
                        if (
                            required_state_map.get((EventTypes.Member, local_user2_id))
                            is not None
                        ):
                            break
                elif membership_action == Membership.LEAVE:
                    if remote_room_id not in response_body["rooms"].keys():
                        break
                else:
                    raise NotImplementedError(
                        "This test does not support this membership action yet"
                    )

                # Prevent tight-looping to allow the `test_timeout` to work
                time.sleep(0.1)

        # Make sure that we let hs2 know about the new membership event
        self.assertIncludes(
            collected_pdus_from_hs1_federation_send,
            {expected_pdu_event_id},
            exact=True,
            message="Expected to find the event ID of the user2 membership to be sent from hs1 over federation to hs2",
        )


class OutOfBandMembershipStateAfterTests(unittest.FederatingHomeserverTestCase):
    """
    Out-of-band memberships are outliers, so they are not part of the room state
    that sync computes. Check that `state_after` reports them anyway.
    """

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)

        self.user_id = self.register_user("user1", "pass")
        self.user_tok = self.login(self.user_id, "pass")
        self.room_version = RoomVersions.V11

    def _receive_invite(self, room_id: str) -> str:
        """Have the remote server invite the user to the given room.

        Returns:
            The ID of the invite event.
        """
        invite_pdu = self.add_hashes_and_signatures_from_other_server(
            {
                "room_id": room_id,
                "sender": f"@remote-user:{self.OTHER_SERVER_NAME}",
                "depth": 1,
                "origin_server_ts": 1,
                "type": EventTypes.Member,
                "state_key": self.user_id,
                "content": {"membership": Membership.INVITE},
                "auth_events": [],
                "prev_events": [],
            },
            self.room_version,
        )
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

    def _reject_invite(self, invite_event_id: str) -> str:
        """Reject the invite with a locally generated out-of-band leave, as when the
        inviting server is unreachable.

        Returns:
            The ID of the leave event.
        """
        with patch.object(
            self.hs.get_federation_handler(),
            "do_remotely_reject_invite",
            side_effect=Exception(),
        ):
            leave_event_id, _ = self.get_success(
                self.hs.get_room_member_handler().remote_reject_invite(
                    invite_event_id,
                    txn_id=None,
                    requester=create_requester(self.user_id),
                    content={},
                )
            )
        return leave_event_id

    def _sync_state_after(
        self, room_id: str, since: str | None = None
    ) -> dict[tuple[str, str], str]:
        """Sync with `use_state_after`, including left rooms.

        Returns:
            The `state_after` of the given left room, as a map from
            (type, state_key) to event ID.
        """
        sync_filter = json.dumps({"room": {"include_leave": True}})
        path = f"/_matrix/client/v3/sync?use_state_after=true&filter={sync_filter}"
        if since is not None:
            path += f"&since={since}"

        channel = self.make_request("GET", path, access_token=self.user_tok)
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        return {
            (event["type"], event["state_key"]): event["event_id"]
            for event in channel.json_body["rooms"]["leave"][room_id]["state_after"][
                "events"
            ]
        }

    def test_rejected_invite_incremental_sync(self) -> None:
        """An incremental sync reports the rejection of a remote invite in
        `state_after`."""
        room_id = f"!remote-room:{self.OTHER_SERVER_NAME}"
        invite_event_id = self._receive_invite(room_id)

        channel = self.make_request("GET", "/sync", access_token=self.user_tok)
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        since = channel.json_body["next_batch"]

        leave_event_id = self._reject_invite(invite_event_id)

        self.assertEqual(
            self._sync_state_after(room_id, since=since),
            {(EventTypes.Member, self.user_id): leave_event_id},
        )

    def test_rejected_invite_deoutliered_incremental_sync(self) -> None:
        """An incremental sync reports the rejection of a remote invite in
        `state_after` when the leave stopped being an outlier before the sync, as
        when another local user joins the room."""
        room_id = f"!remote-room:{self.OTHER_SERVER_NAME}"
        invite_event_id = self._receive_invite(room_id)

        channel = self.make_request("GET", "/sync", access_token=self.user_tok)
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        since = channel.json_body["next_batch"]

        leave_event_id = self._reject_invite(invite_event_id)

        state_group = self.get_success(
            self.hs.get_datastores().state.store_state_group(
                leave_event_id,
                room_id,
                prev_group=None,
                delta_ids=None,
                current_state_ids={(EventTypes.Member, self.user_id): leave_event_id},
            )
        )
        leave_event = self.get_success(
            self.hs.get_datastores().main.get_event(leave_event_id)
        )
        # Persist the leave again with state as a backfilled event, so it is no
        # longer an outlier.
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
                backfilled=True,
            )
        )
        stored = self.get_success(
            self.hs.get_datastores().main.get_event(leave_event_id)
        )
        self.assertFalse(stored.internal_metadata.is_outlier())
        self.assertTrue(stored.internal_metadata.is_out_of_band_membership())

        self.assertEqual(
            self._sync_state_after(room_id, since=since),
            {(EventTypes.Member, self.user_id): leave_event_id},
        )

    def test_rejected_reinvite_initial_sync(self) -> None:
        """When the user was in the room before rejecting a remote re-invite, an
        initial sync keeps the room's state in `state_after` and reports the
        rejection as the user's membership."""
        room_id = self.helper.create_room_as(
            self.user_id,
            room_version=self.room_version.identifier,
            tok=self.user_tok,
        )
        name_event_id = self.helper.send_state(
            room_id, EventTypes.Name, {"name": "the room"}, tok=self.user_tok
        )["event_id"]
        # The only local member leaves, so the server leaves the room.
        self.helper.leave(room_id, self.user_id, tok=self.user_tok)

        # The re-invite and its rejection are outliers: the server is no longer
        # in the room, so neither is part of the room state it knows.
        invite_event_id = self._receive_invite(room_id)
        leave_event_id = self._reject_invite(invite_event_id)

        state_after = self._sync_state_after(room_id)
        self.assertEqual(state_after[(EventTypes.Name, "")], name_event_id)
        self.assertEqual(state_after[(EventTypes.Member, self.user_id)], leave_event_id)

    def test_rejected_invite_excluded_room(self) -> None:
        """An initial sync does not return a rejected remote invite in a room
        excluded by the sync filter."""
        room_id = f"!remote-room:{self.OTHER_SERVER_NAME}"
        invite_event_id = self._receive_invite(room_id)
        self._reject_invite(invite_event_id)

        sync_filter = json.dumps(
            {"room": {"include_leave": True, "not_rooms": [room_id]}}
        )
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v3/sync?use_state_after=true&filter={sync_filter}",
            access_token=self.user_tok,
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertNotIn(room_id, channel.json_body.get("rooms", {}).get("leave", {}))


class _OutOfBandInviteTestCase(unittest.FederatingHomeserverTestCase):
    """Helpers for tests of out-of-band invites received over federation `/invite`."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.store = hs.get_datastores().main
        self.storage_controllers = hs.get_storage_controllers()

        self.alice = self.register_user("alice", "pass")
        self.alice_tok = self.login("alice", "pass")
        # A local user who has never been in the room.
        self.bob = self.register_user("bob", "pass")
        self.bob_tok = self.login("bob", "pass")

        # A user on the remote server, who is NOT in the room.
        self.mallory = f"@mallory:{self.OTHER_SERVER_NAME}"
        # A user on the remote server who will be joined to the room.
        self.rita = f"@rita:{self.OTHER_SERVER_NAME}"

        self.ts = self.clock.time_msec()

    def _alice_creates_private_room(
        self, room_version: RoomVersion, join_rule: str = "invite"
    ) -> str:
        self.assertNotEqual(join_rule, "public")  # we're making a private room

        room_id = self.helper.create_room_as(
            self.alice,
            is_public=False,
            room_version=room_version.identifier,
            tok=self.alice_tok,
        )
        if join_rule != "invite":  # e.g. for 'knock'
            self.helper.send_state(
                room_id,
                EventTypes.JoinRules,
                {"join_rule": join_rule},
                tok=self.alice_tok,
            )
        return room_id

    def _send_remote_invite(
        self,
        room_id: str,
        room_version: RoomVersion,
        *,
        sender: str,
        target: str,
        auth_events: list[str],
        prev_events: list[str],
        depth: int = 10,
    ) -> str:
        """Send an invite from `sender` (a remote user) to `target` (a local user)
        over federation `/invite`."""
        event_dict: JsonDict = {
            "room_id": room_id,
            "sender": sender,
            "depth": depth,
            "origin_server_ts": self.ts,
            "type": EventTypes.Member,
            "state_key": target,
            "content": {"membership": Membership.INVITE},
            "auth_events": auth_events,
            "prev_events": prev_events,
        }
        self.add_hashes_and_signatures_from_other_server(event_dict, room_version)
        event_id = make_test_event(dict(event_dict), room_version).event_id

        channel = self.make_signed_federation_request(
            "PUT",
            f"/_matrix/federation/v2/invite/{room_id}/{event_id}",
            content={
                "event": event_dict,
                "invite_room_state": [],
                "room_version": room_version.identifier,
            },
        )
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)

        membership, member_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(target, room_id)
        )
        self.assertEqual(membership, Membership.INVITE)
        self.assertEqual(member_event_id, event_id)
        return event_id

    def _send_invite_from_outside_room(
        self, room_id: str, room_version: RoomVersion, *, target: str
    ) -> str:
        """Send an invite to `target` from mallory, who is not in the room."""
        return self._send_remote_invite(
            room_id,
            room_version,
            sender=self.mallory,
            target=target,
            auth_events=[],
            prev_events=[],
        )

    def _assert_bob_not_in_room(self, room_id: str) -> None:
        state = self.get_success(
            self.storage_controllers.state.get_current_state_ids(room_id)
        )
        self.assertNotIn((EventTypes.Member, self.bob), state)
        self.assertNotIn(
            self.bob, self.get_success(self.store.get_users_in_room(room_id))
        )
        # sanity check: bob can't scrollback
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v3/rooms/{room_id}/messages?dir=b",
            access_token=self.bob_tok,
        )
        self.assertEqual(channel.code, HTTPStatus.FORBIDDEN, channel.json_body)


class OutOfBandInviteNotInRoomStateTests(_OutOfBandInviteTestCase):
    """
    Tests for out-of-band invites (received over `/invite`) to a room we are
    participating in, which the room state doesn't allow (e.g. sent by a server that
    isn't in the room).

    Such an invite must not be used to authorise a local membership change.
    """

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        # The remote server refuses any request we make to it (e.g. `/make_leave`
        # when rejecting its invite).
        self.federation_http_client = Mock()
        self.federation_http_client.get_json = AsyncMock(
            side_effect=HttpResponseException(
                HTTPStatus.FORBIDDEN, "Forbidden", b'{"errcode": "M_FORBIDDEN"}'
            )
        )
        return self.setup_test_homeserver(
            federation_http_client=self.federation_http_client
        )

    @parameterized.expand(
        [
            (RoomVersions.V10, "invite"),
            (RoomVersions.V11, "invite"),
            (RoomVersions.V12, "invite"),
            (RoomVersions.V12, "knock"),
        ]
    )
    def test_cannot_join_with_invite_from_server_outside_room(
        self, room_version: RoomVersion, join_rule: str
    ) -> None:
        """
        A local user can't join an invite-only room we are in by using an invite sent
        over federation by a server that isn't in the room.
        """
        room_id = self._alice_creates_private_room(room_version, join_rule)

        # Neither mallory nor bob are in the private room.
        self._send_invite_from_outside_room(room_id, room_version, target=self.bob)

        # Bob tries to join, and should not be able to.
        self.helper.join(
            room_id, self.bob, tok=self.bob_tok, expect_code=HTTPStatus.FORBIDDEN
        )
        self._assert_bob_not_in_room(room_id)

    @parameterized.expand([("never_joined",), ("left",), ("banned",)])
    def test_can_reject_invite_from_server_outside_room(
        self, previous_membership: str
    ) -> None:
        """
        A local user can still reject an invite that a server outside the room sent
        them, whatever their membership in the room state. The rejection is an
        out-of-band leave, and doesn't touch the room state.
        """
        room_version = RoomVersions.V12
        room_id = self._alice_creates_private_room(room_version)
        if previous_membership == "left":
            self.helper.invite(room_id, self.alice, self.bob, tok=self.alice_tok)
            self.helper.join(room_id, self.bob, tok=self.bob_tok)
            self.helper.leave(room_id, self.bob, tok=self.bob_tok)
        elif previous_membership == "banned":
            self.helper.ban(room_id, self.alice, self.bob, tok=self.alice_tok)
        state_before = self.get_success(
            self.storage_controllers.state.get_current_state_ids(room_id)
        )

        # mallory is not in the private room.
        invite_event_id = self._send_invite_from_outside_room(
            room_id, room_version, target=self.bob
        )

        # The remote server refuses `/make_leave`, so we reject the invite with a
        # local out-of-band leave. (If bob already left, this request is identical to
        # his previous leave, which must not be returned as a duplicate.)
        self.helper.leave(room_id, self.bob, tok=self.bob_tok)

        membership, leave_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(self.bob, room_id)
        )
        self.assertEqual(membership, Membership.LEAVE)
        assert leave_event_id is not None
        leave_event = self.get_success(self.store.get_event(leave_event_id))
        self.assertTrue(leave_event.internal_metadata.is_out_of_band_membership())
        self.assertEqual(leave_event.prev_event_ids(), [invite_event_id])

        # The room state is untouched.
        self.assertEqual(
            self.get_success(
                self.storage_controllers.state.get_current_state_ids(room_id)
            ),
            state_before,
        )
        self.assertNotIn(
            self.bob, self.get_success(self.store.get_users_in_room(room_id))
        )

        # The invite is no longer shown to bob.
        channel = self.make_request("GET", "/sync", access_token=self.bob_tok)
        self.assertEqual(channel.code, HTTPStatus.OK, channel.json_body)
        self.assertNotIn(room_id, channel.json_body.get("rooms", {}).get("invite", {}))

    def test_joined_user_with_invite_from_server_outside_room_can_leave(self) -> None:
        """
        An invite from a server outside the room replaces a joined user's local
        membership. The user can still leave the room with a real leave event, rather
        than only rejecting the invite.
        """
        room_version = RoomVersions.V12
        room_id = self._alice_creates_private_room(room_version)
        self.helper.invite(room_id, self.alice, self.bob, tok=self.alice_tok)
        self.helper.join(room_id, self.bob, tok=self.bob_tok)

        # mallory is not in the private room.
        self._send_invite_from_outside_room(room_id, room_version, target=self.bob)

        self.helper.leave(room_id, self.bob, tok=self.bob_tok)

        state = self.get_success(
            self.storage_controllers.state.get_current_state_ids(room_id)
        )
        leave_event = self.get_success(
            self.store.get_event(state[(EventTypes.Member, self.bob)])
        )
        self.assertEqual(leave_event.membership, Membership.LEAVE)
        self.assertEqual(leave_event.sender, self.bob)
        self.assertFalse(leave_event.internal_metadata.is_out_of_band_membership())
        self.assertNotIn(
            self.bob, self.get_success(self.store.get_users_in_room(room_id))
        )
        membership, member_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(self.bob, room_id)
        )
        self.assertEqual(membership, Membership.LEAVE)
        self.assertEqual(member_event_id, leave_event.event_id)

    def test_can_join_with_valid_invite_not_yet_received_over_send(self) -> None:
        """
        A valid invite from a remote member of the room, which we have received over
        `/invite` but not yet over `/send`, can still be used to join (#18075).
        """
        room_version = RoomVersions.V12
        room_id = self._alice_creates_private_room(room_version)

        # rita joins from the remote server
        self.get_success(
            event_injection.inject_member_event(
                self.hs, room_id, self.alice, Membership.INVITE, target=self.rita
            )
        )
        rita_join = self.get_success(
            event_injection.inject_member_event(
                self.hs, room_id, self.rita, Membership.JOIN
            )
        )
        state = self.get_success(
            self.storage_controllers.state.get_current_state_ids(room_id)
        )

        invite_event_id = self._send_remote_invite(
            room_id,
            room_version,
            sender=self.rita,
            target=self.bob,
            auth_events=[
                state[(EventTypes.PowerLevels, "")],
                state[(EventTypes.JoinRules, "")],
                rita_join.event_id,
            ],
            prev_events=[rita_join.event_id],
        )

        self.helper.join(room_id, self.bob, tok=self.bob_tok)

        membership, join_event_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(self.bob, room_id)
        )
        self.assertEqual(membership, Membership.JOIN)
        assert join_event_id is not None
        join_event = self.get_success(self.store.get_event(join_event_id))
        self.assertIn(invite_event_id, join_event.auth_event_ids())
        self.assertIn(self.bob, self.get_success(self.store.get_users_in_room(room_id)))


class OutOfBandInviteReceivedWhileNotInRoomTests(_OutOfBandInviteTestCase):
    """
    An invite received while we weren't in the room (so it couldn't be checked
    against the room) must not authorise a local join after we rejoin the room.
    """

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.federation_transport_client = Mock(
            spec=["make_membership_event", "send_join_v2"]
        )
        self.federation_transport_client.make_membership_event = AsyncMock()
        self.federation_transport_client.send_join_v2 = AsyncMock()
        return self.setup_test_homeserver(
            federation_transport_client=self.federation_transport_client
        )

    def _is_host_in_room(self, room_id: str) -> bool:
        return self.get_success(
            self.hs.get_event_auth_handler().is_host_in_room(room_id, self.hs.hostname)
        )

    def test_cannot_join_with_invite_received_while_not_in_room(self) -> None:
        room_version = RoomVersions.V12
        room_id = self._alice_creates_private_room(room_version)

        # rita (on the remote server) joins, then alice leaves: the local server is no longer in
        # the room.
        self.get_success(
            event_injection.inject_member_event(
                self.hs, room_id, self.alice, Membership.INVITE, target=self.rita
            )
        )
        self.get_success(
            event_injection.inject_member_event(
                self.hs, room_id, self.rita, Membership.JOIN
            )
        )
        state_before_leave = dict(
            self.get_success(
                self.storage_controllers.state.get_current_state_ids(room_id)
            )
        )
        self.helper.leave(room_id, self.alice, tok=self.alice_tok)
        self.assertFalse(self._is_host_in_room(room_id))
        _, alice_leave_id = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(
                self.alice, room_id
            )
        )
        assert alice_leave_id is not None
        alice_leave = self.get_success(self.store.get_event(alice_leave_id))

        # While we are outside the room, Mallory (who is not in the room) invites bob.
        self._send_invite_from_outside_room(room_id, room_version, target=self.bob)

        # rita invites alice back, and alice rejoins through rita's server.
        state = dict(state_before_leave)
        state[(EventTypes.Member, self.alice)] = alice_leave_id
        alice_invite_id = self._send_remote_invite(
            room_id,
            room_version,
            sender=self.rita,
            target=self.alice,
            auth_events=[
                state[(EventTypes.PowerLevels, "")],
                state[(EventTypes.JoinRules, "")],
                state[(EventTypes.Member, self.rita)],
                alice_leave_id,
            ],
            prev_events=[alice_leave_id],
            depth=alice_leave.depth + 1,
        )
        self.federation_transport_client.make_membership_event.return_value = {
            "room_version": room_version.identifier,
            "event": {
                "type": EventTypes.Member,
                "room_id": room_id,
                "sender": self.alice,
                "state_key": self.alice,
                "content": {"membership": Membership.JOIN},
                "prev_events": [alice_invite_id],
                "auth_events": [
                    state[(EventTypes.PowerLevels, "")],
                    state[(EventTypes.JoinRules, "")],
                    alice_invite_id,
                ],
                "depth": alice_leave.depth + 2,
                "origin_server_ts": self.ts,
            },
        }
        state[(EventTypes.Member, self.alice)] = alice_invite_id
        self.federation_transport_client.send_join_v2.return_value = SendJoinResponse(
            auth_events=[],
            state=[
                make_test_pdu_event(
                    self.get_success(self.store.get_event(event_id)).get_pdu_json(),
                    room_version,
                )
                for event_id in state.values()
            ],
            event_dict={},
            event=None,
        )
        self.helper.join(room_id, self.alice, tok=self.alice_tok)
        self.federation_transport_client.send_join_v2.assert_awaited_once()
        self.assertTrue(self._is_host_in_room(room_id))

        # bob's invite is still his membership, but it doesn't let him join.
        membership, _ = self.get_success(
            self.store.get_local_current_membership_for_user_in_room(self.bob, room_id)
        )
        self.assertEqual(membership, Membership.INVITE)
        self.helper.join(
            room_id, self.bob, tok=self.bob_tok, expect_code=HTTPStatus.FORBIDDEN
        )
        # bob's join was attempted locally, not through another server.
        self.federation_transport_client.send_join_v2.assert_awaited_once()
        self._assert_bob_not_in_room(room_id)
