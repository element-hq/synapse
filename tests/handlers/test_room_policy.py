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
from unittest import mock

import signedjson
from parameterized import parameterized
from signedjson.key import encode_verify_key_base64, get_verify_key

from twisted.internet import defer
from twisted.internet.testing import MemoryReactor
from twisted.web.client import Agent

from synapse.api.constants import EventTypes
from synapse.api.errors import Codes, HttpResponseException, SynapseError
from synapse.crypto.event_signing import compute_event_signature
from synapse.events import EventBase
from synapse.federation.transport.client import TransportLayerClient
from synapse.handlers.room_policy import POLICY_SERVER_KEY_ID
from synapse.rest import admin
from synapse.rest.client import filter, login, room, sync
from synapse.server import HomeServer
from synapse.types import JsonDict, UserID
from synapse.util.clock import Clock

from tests import unittest
from tests.test_utils import FakeResponse, event_injection
from tests.test_utils.event_builders import make_test_event


class RoomPolicyTestCase(unittest.FederatingHomeserverTestCase):
    """Tests room policy handler."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        filter.register_servlets,
        sync.register_servlets,
    ]

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        # mock out the federation transport client
        self.mock_federation_transport_client = mock.Mock(
            spec=[
                "ask_policy_server_to_sign_event",
            ]
        )
        self.mock_federation_transport_client.ask_policy_server_to_sign_event = (
            mock.AsyncMock()
        )
        return super().setup_test_homeserver(
            federation_transport_client=self.mock_federation_transport_client
        )

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.hs = hs
        self.handler = hs.get_room_policy_handler()
        main_store = self.hs.get_datastores().main

        # Create a room
        self.creator = self.register_user("creator", "test1234")
        self.creator_token = self.login("creator", "test1234")
        self.room_id = self.helper.create_room_as(
            room_creator=self.creator, tok=self.creator_token
        )
        room_version = self.get_success(main_store.get_room_version(self.room_id))
        self.room_version = room_version
        self.signing_key = signedjson.key.generate_signing_key("policy_server")

        # Create some sample events
        self.spammy_event = make_test_event(
            room_version=room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is a spammy event.",
                },
            },
        )
        self.not_spammy_event = make_test_event(
            room_version=room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@not_spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is a NOT spammy event.",
                },
            },
        )

        # Mock policy server actions on signing events
        async def policy_server_signs_event(
            destination: str, pdu: EventBase, timeout: int | None = None
        ) -> JsonDict | None:
            sigs = compute_event_signature(
                pdu.room_version,
                pdu.get_dict(),
                self.OTHER_SERVER_NAME,
                self.signing_key,
            )
            # Only return the new signature like the policy server spec says,
            # not any others that were already in the event
            return {
                self.OTHER_SERVER_NAME: {
                    POLICY_SERVER_KEY_ID: sigs[self.OTHER_SERVER_NAME][
                        POLICY_SERVER_KEY_ID
                    ]
                }
            }

        async def policy_server_signs_event_with_wrong_key(
            destination: str, pdu: EventBase, timeout: int | None = None
        ) -> JsonDict | None:
            sk = signedjson.key.generate_signing_key("policy_server")
            sigs = compute_event_signature(
                pdu.room_version,
                pdu.get_dict(),
                self.OTHER_SERVER_NAME,
                sk,
            )
            return sigs

        async def policy_server_refuses_to_sign_event(
            destination: str, pdu: EventBase, timeout: int | None = None
        ) -> JsonDict | None:
            # Policy servers refuse to sign an event by returning an error.
            raise HttpResponseException(
                403,
                "Forbidden",
                b'{"errcode": "M_FORBIDDEN", "error": "This event is spam."}',
            )

        async def policy_server_returns_no_signature(
            destination: str, pdu: EventBase, timeout: int | None = None
        ) -> JsonDict | None:
            return {}

        async def policy_server_event_sign_error(
            destination: str, pdu: EventBase, timeout: int | None = None
        ) -> JsonDict | None:
            raise HttpResponseException(
                500, "Internal Server Error", b'{"errcode": "M_UNKNOWN"}'
            )

        self.policy_server_signs_event = policy_server_signs_event
        self.policy_server_refuses_to_sign_event = policy_server_refuses_to_sign_event
        self.policy_server_returns_no_signature = policy_server_returns_no_signature
        self.policy_server_event_sign_error = policy_server_event_sign_error
        self.policy_server_signs_event_with_wrong_key = (
            policy_server_signs_event_with_wrong_key
        )

    def _add_policy_server_to_room(self, public_key: str | None = None) -> None:
        # Inject a member event into the room
        policy_user_id = f"@policy:{self.OTHER_SERVER_NAME}"
        self.get_success(
            event_injection.inject_member_event(
                self.hs, self.room_id, policy_user_id, "join"
            )
        )
        content: JsonDict = {
            "via": self.OTHER_SERVER_NAME,
        }
        if public_key is not None:
            content["public_keys"] = {
                "ed25519": public_key,
            }
        self.helper.send_state(
            self.room_id,
            EventTypes.RoomPolicy,
            content,
            tok=self.creator_token,
            state_key="",
        )

    def _sign_with_random_key(self, server_name: str, event: EventBase) -> None:
        non_policyserver_key = signedjson.key.generate_signing_key(
            "non_policyserver_key"
        )
        event.signatures.update(
            compute_event_signature(
                event.room_version,
                event.get_dict(),
                server_name,
                non_policyserver_key,
            )
        )

    def test_no_policy_event_set(self) -> None:
        # We don't need to modify the room state at all - we're testing the default
        # case where a room doesn't use a policy server.
        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_empty_policy_event_set(self) -> None:
        self.helper.send_state(
            self.room_id,
            EventTypes.RoomPolicy,
            {
                # empty content (no `via`)
            },
            tok=self.creator_token,
            state_key="",
        )

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_nonstring_policy_event_set(self) -> None:
        self.helper.send_state(
            self.room_id,
            EventTypes.RoomPolicy,
            {
                "via": 42,  # should be a server name
            },
            tok=self.creator_token,
            state_key="",
        )

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_self_policy_event_set(self) -> None:
        self.helper.send_state(
            self.room_id,
            EventTypes.RoomPolicy,
            {
                # We ignore events when the policy server is ourselves (for now?)
                "via": (UserID.from_string(self.creator)).domain,
            },
            tok=self.creator_token,
            state_key="",
        )

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_invalid_server_policy_event_set(self) -> None:
        self.helper.send_state(
            self.room_id,
            EventTypes.RoomPolicy,
            {
                "via": "|this| is *not* a (valid) server name.com",
            },
            tok=self.creator_token,
            state_key="",
        )

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_not_in_room_policy_event_set(self) -> None:
        self.helper.send_state(
            self.room_id,
            EventTypes.RoomPolicy,
            {
                "via": f"x.{self.OTHER_SERVER_NAME}",
            },
            tok=self.creator_token,
            state_key="",
        )

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_missing_public_key_event_set(self) -> None:
        """
        Tests that a missing public key in the `m.room.policy` state event (an invalid
        configuration) is treated as though there is no policy server configured, thus
        allowing all events.
        """
        self._add_policy_server_to_room()  # no public_key

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)

    def test_spammy_event_is_spam(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)

        # Explicitly configure the policy server mock to refuse to sign the event.
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_refuses_to_sign_event

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, False)

        # Ensure we actually contacted the policy server once for this event.
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.assert_awaited_once()

    def test_unstable_policy_event_is_ignored(self) -> None:
        """
        Tests that the unstable `org.matrix.msc4284.policy` state event no longer
        configures a policy server for the room.
        """
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self.get_success(
            event_injection.inject_member_event(
                self.hs, self.room_id, f"@policy:{self.OTHER_SERVER_NAME}", "join"
            )
        )
        # The unstable event carried the key in `public_key` rather than `public_keys`.
        self.helper.send_state(
            self.room_id,
            "org.matrix.msc4284.policy",
            {"via": self.OTHER_SERVER_NAME, "public_key": verify_key_str},
            tok=self.creator_token,
            state_key="",
        )
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_refuses_to_sign_event

        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, True)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.assert_not_awaited()

    def test_unstable_policy_event_is_not_exempt(self) -> None:
        """
        Tests that only the stable `m.room.policy` state event is exempt from policy
        server checks: an `org.matrix.msc4284.policy` state event is checked like any
        other event.
        """
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "org.matrix.msc4284.policy",
                "state_key": "",
                "sender": "@spammy:example.org",
                "content": {"via": "spammy.example.org"},
            },
        )
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_refuses_to_sign_event

        ok = self.get_success(self.handler.is_event_allowed(event))
        self.assertEqual(ok, False)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.assert_awaited_once()

    def test_policy_server_returns_no_signature(self) -> None:
        """
        Tests that an event is still rejected when the policy server responds to
        `/sign` without a signature. Policy servers refuse with an error, but a
        response without a signature must not let the event through.
        """
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_returns_no_signature

        # Events received over federation are rejected...
        ok = self.get_success(self.handler.is_event_allowed(self.spammy_event))
        self.assertEqual(ok, False)

        # ...and so are events sent by local users.
        self.helper.send_event(
            self.room_id,
            "m.room.message",
            {"body": "honk", "msgtype": "m.text"},
            tok=self.creator_token,
            expect_code=HTTPStatus.FORBIDDEN,
        )

    def test_signed_event_is_not_spam(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is a signed event.",
                },
            },
        )

        # We're going to sign the event and check it marks the event as not-spam, without hitting the
        # policy server
        sigs = compute_event_signature(
            event.room_version,
            event.get_dict(),
            self.OTHER_SERVER_NAME,
            self.signing_key,
        )
        event.signatures.update(sigs)

        ok = self.get_success(self.handler.is_event_allowed(event))
        self.assertEqual(ok, True)

    def test_ask_policy_server_to_sign_event_ok(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is another signed event.",
                },
            },
        )
        # Sign the event as the origin server first, since that's what events passed to
        # ask_policy_server_to_sign_event will generally look like. The exact key used
        # here isn't important.
        self._sign_with_random_key("example.org", event)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_signs_event
        self.get_success(
            self.handler.ask_policy_server_to_sign_event(event, verify=True)
        )
        # Standard success case: event has signatures from the origin and the policy server
        self.assertEqual(
            {
                server: len(signatures)
                for server, signatures in event.signatures.as_dict().items()
            },
            {"example.org": 1, self.OTHER_SERVER_NAME: 1},
            f"Expected signatures for the origin homeserver (example.org) and policy server ({self.OTHER_SERVER_NAME})",
        )

    def test_ask_origin_server_to_sign_event_doesnt_replace_signatures(self) -> None:
        """
        ``ask_policy_server_to_sign_event`` has had bugs where it accidentally overwrote
        the origin server's signature in the case where the origin server has the same
        server name as the policy server (each have their own signing key). This test is
        otherwise equivalent to the success case test above, but the server name for
        origin event sending server and the policy server are the same and we want to
        ensure both signatures are preserved.
        """
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:" + self.OTHER_SERVER_NAME,
                "content": {
                    "msgtype": "m.text",
                    "body": "This is another signed event.",
                },
            },
        )
        # Sign the event as the origin server that sent the event, which in this case
        # has the same server name as the policy server. We're using a different key
        # than `self.signing_key` (for the policy server), as the ed25519:policy_server
        # key is only used for policy server signatures, not any other federation traffic
        # even when the origin server and policy are logically the same server.
        self._sign_with_random_key(self.OTHER_SERVER_NAME, event)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_signs_event
        self.get_success(
            self.handler.ask_policy_server_to_sign_event(event, verify=True)
        )
        # Less common success case: the event origin server is logically the same as
        # the policy server, so there will be two signatures from one server name.
        # It's important to make sure both signatures are preserved.
        self.assertEqual(
            {
                server: len(signatures)
                for server, signatures in event.signatures.as_dict().items()
            },
            {self.OTHER_SERVER_NAME: 2},
            f"Expected 2 signatures for the origin server and policy server under the same server name ({self.OTHER_SERVER_NAME}) but with different keys",
        )

    def test_ask_policy_server_to_sign_event_refuses(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is spam and is refused.",
                },
            },
        )
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_refuses_to_sign_event
        fail = self.get_failure(
            self.handler.ask_policy_server_to_sign_event(event, verify=True),
            SynapseError,
        )
        self.assertIsInstance(fail.value, SynapseError)
        self.assertEqual(fail.value.code, 403)
        self.assertEqual(fail.value.errcode, Codes.FORBIDDEN)
        self.assertEqual(fail.value.msg, "This event is spam.")
        self.assertEqual(len(event.signatures), 0)

    def test_ask_policy_server_to_sign_event_cannot_reach(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is spam and is refused.",
                },
            },
        )
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_event_sign_error
        fail = self.get_failure(
            self.handler.ask_policy_server_to_sign_event(event, verify=True),
            SynapseError,
        )
        self.assertIsInstance(fail.value, SynapseError)
        self.assertEqual(fail.value.code, 500)
        self.assertEqual(len(event.signatures), 0)

    def test_ask_policy_server_to_sign_event_wrong_sig(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_signs_event_with_wrong_key
        unverified_event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is signed but with the wrong key.",
                },
            },
        )
        # verify=False so it passes
        self.get_success(
            self.handler.ask_policy_server_to_sign_event(unverified_event, verify=False)
        )
        self.assertEqual(len(unverified_event.signatures), 1)

        verified_event = make_test_event(
            room_version=self.room_version,
            internal_metadata_dict={},
            event_dict={
                "room_id": self.room_id,
                "type": "m.room.message",
                "sender": "@spammy:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "This is signed but with the wrong key.",
                },
            },
        )
        # verify=True so it fails
        self.get_failure(
            self.handler.ask_policy_server_to_sign_event(verified_event, verify=True),
            SynapseError,
        )

    def test_policy_server_signatures_end_to_end(self) -> None:
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)
        self.mock_federation_transport_client.ask_policy_server_to_sign_event.side_effect = self.policy_server_signs_event
        # Send an event and ensure we get a policy server signature on it.
        resp = self.helper.send_event(
            self.room_id,
            "m.room.message",
            {"body": "honk", "msgtype": "m.text"},
            tok=self.creator_token,
        )
        ev = self._fetch_federation_event(resp["event_id"])
        assert ev is not None
        sig = (
            ev.get("signatures", {})
            .get(self.OTHER_SERVER_NAME, {})
            .get(POLICY_SERVER_KEY_ID, None)
        )
        self.assertNotEquals(
            sig,
            None,
            f"event did not include policy server signature, signature block = {ev.get('signatures', None)}",
        )

    def _fetch_federation_event(self, event_id: str) -> JsonDict | None:
        # Request federation events to see the signatures
        channel = self.make_request(
            "POST",
            "/_matrix/client/v3/user/%s/filter" % (self.creator),
            {"event_format": "federation"},
            self.creator_token,
        )
        self.assertEqual(channel.code, 200)
        filter_id = channel.json_body["filter_id"]
        # Note: we could use `/context`, but given we don't test that neutral events are
        # delivered over `/sync` anywhere else, might as well implicitly test it here.
        channel = self.make_request(
            "GET",
            "/sync?filter=%s" % filter_id,
            access_token=self.creator_token,
        )
        self.assertEqual(channel.code, 200, channel.result)

        for ev in channel.json_body["rooms"]["join"][self.room_id]["timeline"][
            "events"
        ]:
            if ev["event_id"] == event_id:
                return ev
        return None

    def _mock_policy_server_response_with_http_error(
        self,
        status: HTTPStatus,
        error_body: JsonDict,
    ) -> None:
        """
        Make the policy server reply to its `/sign` endpoint with an error.

        Args:
            status: the HTTP status to return
            error_body: the JSON error body to return
        """

        def request(
            method: bytes,
            uri: bytes,
            headers: object = None,
            bodyProducer: object = None,
        ) -> "defer.Deferred":
            # For our test, we don't expect any other outbound request
            assert b"/_matrix/policy/v1/sign" in uri, (
                f"unexpected outbound request to {uri!r}"
            )
            return defer.succeed(
                FakeResponse.json(
                    code=status,
                    payload=error_body,
                )
            )

        fake_agent = mock.create_autospec(Agent, spec_set=True)
        fake_agent.request.side_effect = request
        self.handler._federation_client.transport_layer = TransportLayerClient(self.hs)
        self.hs.get_federation_http_client().agent = fake_agent

    @parameterized.expand(
        (
            (
                HTTPStatus.IM_A_TEAPOT,
                {"errcode": "M_FORBIDDEN", "error": "No coffee here"},
                HTTPStatus.IM_A_TEAPOT,
                {"errcode": "M_FORBIDDEN", "error": "No coffee here"},
            ),
            # This case is https://github.com/element-hq/synapse/security/advisories/GHSA-95fh-hv8c-chvq
            # The error is rewritten for safety.
            (
                HTTPStatus.UNAUTHORIZED,
                {"errcode": "M_UNKNOWN_TOKEN", "error": "unknown token"},
                HTTPStatus.BAD_REQUEST,
                {
                    "errcode": "M_UNKNOWN",
                    "error": "unknown token",
                },
            ),
        )
    )
    def test_policy_server_error_bubbling_to_client(
        self,
        policy_server_error_status: HTTPStatus,
        policy_server_error_body: JsonDict,
        expected_client_facing_error_status: HTTPStatus,
        expected_client_facing_error_body: JsonDict,
    ) -> None:
        """
        Tests how errors from the policy server are forwarded back to clients.

        Regression test for https://github.com/element-hq/synapse/security/advisories/GHSA-95fh-hv8c-chvq
        """

        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)

        # Mock the policy server (at the HTTP level) to return
        # the configured error
        self._mock_policy_server_response_with_http_error(
            policy_server_error_status,
            policy_server_error_body,
        )

        response_body = self.helper.send_event(
            self.room_id,
            "m.room.message",
            {"body": "honk", "msgtype": "m.text"},
            tok=self.creator_token,
            expect_code=expected_client_facing_error_status,
        )

        self.assertEqual(response_body, expected_client_facing_error_body)

    def test_no_fallback_to_unstable_sign_endpoint(self) -> None:
        """
        Tests that a policy server which doesn't support the stable `/sign` endpoint
        isn't retried on the unstable `org.matrix.msc4284` endpoint.
        """
        verify_key_str = encode_verify_key_base64(get_verify_key(self.signing_key))
        self._add_policy_server_to_room(public_key=verify_key_str)

        requested_uris: list[bytes] = []

        def request(
            method: bytes,
            uri: bytes,
            headers: object = None,
            bodyProducer: object = None,
        ) -> "defer.Deferred":
            requested_uris.append(uri)
            return defer.succeed(
                FakeResponse.json(
                    code=HTTPStatus.NOT_FOUND,
                    payload={"errcode": "M_UNRECOGNIZED", "error": "Unrecognized"},
                )
            )

        fake_agent = mock.create_autospec(Agent, spec_set=True)
        fake_agent.request.side_effect = request
        self.handler._federation_client.transport_layer = TransportLayerClient(self.hs)
        self.hs.get_federation_http_client().agent = fake_agent

        self.get_failure(
            self.handler.ask_policy_server_to_sign_event(self.spammy_event),
            SynapseError,
        )
        self.assertEqual(len(requested_uris), 1, requested_uris)
        self.assertIn(b"/_matrix/policy/v1/sign", requested_uris[0])
