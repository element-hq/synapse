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


import json
import urllib.parse
from typing import Any, Mapping
from unittest.mock import Mock

from parameterized import parameterized

from twisted.internet.testing import MemoryReactor

from synapse.api.auth.mas import MasDelegatedAuth
from synapse.rest import admin
from synapse.rest.client import login, register, rendezvous
from synapse.server import HomeServer
from synapse.types import JsonDict, UserID
from synapse.util.clock import Clock

from tests import unittest
from tests.unittest import checked_cast, override_config

STABLE_ENDPOINT = "/_matrix/client/v1/rendezvous"
UNSTABLE_ENDPOINT = "/_matrix/client/unstable/io.element.msc4388/rendezvous"

MAS_CONFIG = {
    "enabled": True,
    "secret": "secret_value",
    "endpoint": "https://issuer",
}


class RendezvousDisabledTestCase(unittest.HomeserverTestCase):
    """
    Test that the MSC4388 rendezvous endpoints are disabled by default when MAS
    is not enabled.
    """

    servlets = [rendezvous.register_servlets]

    @parameterized.expand(
        [["stable", STABLE_ENDPOINT], ["unstable", UNSTABLE_ENDPOINT]]
    )
    def test_disabled(self, test_description: str, endpoint: str) -> None:
        channel = self.make_request("GET", endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 404)
        channel = self.make_request("POST", endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 404)


class RendezvousDefaultModeTestCase(unittest.HomeserverTestCase):
    """
    Test that the MSC4388 rendezvous endpoints are enabled by default in
    `open` mode when MAS is enabled.
    """

    servlets = [rendezvous.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["disable_registration"] = True
        config["matrix_authentication_service"] = MAS_CONFIG
        return config

    @parameterized.expand(
        [["stable", STABLE_ENDPOINT], ["unstable", UNSTABLE_ENDPOINT]]
    )
    def test_open_by_default(self, test_description: str, endpoint: str) -> None:
        channel = self.make_request("GET", endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body["create_available"])

        channel = self.make_request(
            "POST", endpoint, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 200)


class RendezvousWithoutMasTestCase(unittest.HomeserverTestCase):
    """
    Test that the MSC4388 rendezvous endpoints can be enabled without MAS, in
    which case access tokens issued by Synapse are used to authenticate.
    """

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        register.register_servlets,
        rendezvous.register_servlets,
    ]

    def register_guest(self) -> str:
        """Register a guest, returning their access token."""
        channel = self.make_request("POST", "/register?kind=guest", {})
        self.assertEqual(channel.code, 200)
        return channel.json_body["access_token"]

    @override_config({"rendezvous": {"mode": "open"}})
    def test_open(self) -> None:
        channel = self.make_request("GET", STABLE_ENDPOINT, {}, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body["create_available"])

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 200)

    @override_config({"rendezvous": {"mode": "authenticated"}})
    def test_authenticated(self) -> None:
        self.register_user("alice", "password")
        alice_token = self.login("alice", "password")

        # Without an access token we are told that we can't create a session
        channel = self.make_request("GET", STABLE_ENDPOINT, {}, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertIs(channel.json_body["create_available"], False)

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

        # An invalid access token is an error, rather than being treated as
        # unauthenticated
        channel = self.make_request(
            "GET", STABLE_ENDPOINT, {}, access_token="invalid_token"
        )
        self.assertEqual(channel.code, 401)
        self.assertEqual(channel.json_body["errcode"], "M_UNKNOWN_TOKEN")

        # With an access token we can create a session
        channel = self.make_request(
            "GET", STABLE_ENDPOINT, {}, access_token=alice_token
        )
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body["create_available"])

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=alice_token
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]

        # The other device can use the session without authentication
        channel = self.make_request(
            "GET", f"{STABLE_ENDPOINT}/{rendezvous_id}", access_token=None
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")

    @override_config({"allow_guest_access": True, "rendezvous": {"mode": "open"}})
    def test_guest_open(self) -> None:
        """
        Test that a guest can create a session when authentication is not
        required.
        """
        guest_token = self.register_guest()

        channel = self.make_request(
            "GET", STABLE_ENDPOINT, {}, access_token=guest_token
        )
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body["create_available"])

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=guest_token
        )
        self.assertEqual(channel.code, 200)

    @override_config(
        {"allow_guest_access": True, "rendezvous": {"mode": "authenticated"}}
    )
    def test_guest_authenticated(self) -> None:
        """
        Test that a guest is treated as unauthenticated, so cannot create a
        session when authentication is required, and is told so by discovery
        rather than by an error.
        """
        guest_token = self.register_guest()

        channel = self.make_request(
            "GET", STABLE_ENDPOINT, {}, access_token=guest_token
        )
        self.assertEqual(channel.code, 200)
        self.assertIs(channel.json_body["create_available"], False)

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=guest_token
        )
        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

    @override_config(
        {
            "allow_guest_access": True,
            "rendezvous": {"mode": "open", "max_unauthenticated_sessions": 1},
        }
    )
    def test_guest_capacity(self) -> None:
        """
        Test that sessions created by guests count towards the limit on
        unauthenticated sessions.
        """
        guest_token = self.register_guest()
        self.register_user("alice", "password")
        alice_token = self.login("alice", "password")

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=guest_token
        )
        self.assertEqual(channel.code, 200)

        # The guest's session used up the capacity, for guests and for
        # requesters without an access token alike
        for access_token in (guest_token, None):
            channel = self.make_request(
                "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=access_token
            )
            self.assertEqual(channel.code, 429, access_token)
            self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        # Authenticated users are not subject to the limit
        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=alice_token
        )
        self.assertEqual(channel.code, 200)

    @override_config(
        {
            "allow_guest_access": True,
            "rendezvous": {"mode": "open"},
            "rc_rendezvous_create": {"per_second": 0.1, "burst_count": 1},
        }
    )
    def test_guest_create_ratelimited_by_ip(self) -> None:
        """
        Test that creating a session as a guest is ratelimited by client IP
        address, as for a requester without an access token, rather than per
        user.
        """
        first_guest_token = self.register_guest()
        second_guest_token = self.register_guest()
        self.register_user("alice", "password")
        alice_token = self.login("alice", "password")

        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=first_guest_token
        )
        self.assertEqual(channel.code, 200)

        # Another guest, or a requester without an access token, from the same
        # IP address shares the limit
        for access_token in (second_guest_token, None):
            channel = self.make_request(
                "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=access_token
            )
            self.assertEqual(channel.code, 429, access_token)
            self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        # An authenticated user from the same IP address has their own limit
        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=alice_token
        )
        self.assertEqual(channel.code, 200)


class RendezvousServletTestCase(unittest.HomeserverTestCase):
    """
    Test the stable MSC4388 rendezvous endpoints.
    """

    rz_endpoint = STABLE_ENDPOINT
    concurrent_write_errcode = "M_CONCURRENT_WRITE"

    def send_endpoint(self, rendezvous_id: str, txn_id: str) -> str:
        """The endpoint for sending a payload, which includes a transaction ID."""
        return f"{self.rz_endpoint}/{rendezvous_id}/{txn_id}"

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        rendezvous.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()

        # By default, tests run with MAS and the rendezvous API in open mode.
        # Tests can override individual rendezvous options, as
        # `override_config` replaces `rendezvous` wholesale, so the defaults are
        # merged in here.
        config.setdefault("disable_registration", True)
        config.setdefault("matrix_authentication_service", MAS_CONFIG)
        config["rendezvous"] = {
            "mode": "open",
            **(config.get("rendezvous") or {}),
        }
        # Effectively disable ratelimiting, as some tests make a large number of
        # requests, unless the test configures it.
        config.setdefault(
            "rc_rendezvous_create", {"per_second": 10000, "burst_count": 10000}
        )
        config.setdefault(
            "rc_rendezvous_requests", {"per_second": 10000, "burst_count": 10000}
        )

        return config

    def make_homeserver(self, reactor: MemoryReactor, clock: Clock) -> HomeServer:
        self.hs = self.setup_test_homeserver()
        return self.hs

    def setup_mock_oauth(self) -> None:
        """
        This isn't a very elegant way to mock the OAuth API, but it works for our purposes.
        """

        self.auth = checked_cast(MasDelegatedAuth, self.hs.get_auth())

        self._rust_client = Mock(spec=["post"])
        self._rust_client.post = self._mock_oauth_response
        self.auth._rust_http_client = self._rust_client

    async def _mock_oauth_response(
        self,
        url: str,
        response_limit: int,
        headers: Mapping[str, str],
        request_body: str,
    ) -> bytes:
        # get the token from the request body which is form encoded
        parsed_body = urllib.parse.parse_qs(request_body)
        token = parsed_body.get("token", [""])[0]

        if not token.startswith("mock_token_"):
            return bytes(json.dumps({"active": False}).encode("utf-8"))
        token = token.replace("mock_token_", "")

        username, device_id = token.split("_", 1)
        user_id = UserID(username, self.hs.hostname)
        store = self.hs.get_datastores().main

        # Check th user exists in the store
        user_info = await store.get_user_by_id(user_id=user_id.to_string())
        if user_info is None:
            return bytes(json.dumps({"active": False}).encode("utf-8"))

        # Check the device exists in the store
        device = await store.get_device(
            user_id=user_id.to_string(), device_id=device_id
        )
        if device is None:
            return bytes(json.dumps({"active": False}).encode("utf-8"))

        return bytes(
            json.dumps(
                {
                    "active": True,
                    "scope": "urn:matrix:client:device:"
                    + device_id
                    + " urn:matrix:client:api:*",
                    "username": username,
                }
            ).encode("utf-8")
        )

    def register_oauth_user(self, username: str, device_id: str) -> str:
        # Provision the user and the device
        store = self.hs.get_datastores().main
        user_id = UserID(username, self.hs.hostname)

        self.get_success(store.register_user(user_id=user_id.to_string()))
        self.get_success(
            store.store_device(
                user_id=user_id.to_string(),
                device_id=device_id,
                initial_device_display_name=None,
            )
        )
        # Generate an access token for the device
        return "mock_token_" + username + "_" + device_id

    @override_config({"rendezvous": {"mode": "off"}})
    def test_off(self) -> None:
        # Discovery endpoint should return 404
        channel = self.make_request("GET", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 404)
        # Create session should also fail
        channel = self.make_request("POST", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 404)

    def test_rendezvous_public_with_access_token(self) -> None:
        """
        Test that when authentication is not required, a valid access token is
        accepted but an invalid one is rejected rather than ignored.
        """
        self.setup_mock_oauth()
        alice_token = self.register_oauth_user("alice", "device1")

        # Discovery and creating a session should work with a valid token
        channel = self.make_request(
            "GET", self.rz_endpoint, {}, access_token=alice_token
        )
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body.get("create_available"))

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=alice_token,
        )
        self.assertEqual(channel.code, 200)

        # Discovery and creating a session should fail with an invalid token,
        # rather than the request being treated as unauthenticated
        channel = self.make_request(
            "GET", self.rz_endpoint, {}, access_token="invalid_token"
        )
        self.assertEqual(channel.code, 401)
        self.assertEqual(channel.json_body["errcode"], "M_UNKNOWN_TOKEN")

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token="invalid_token",
        )
        self.assertEqual(channel.code, 401)
        self.assertEqual(channel.json_body["errcode"], "M_UNKNOWN_TOKEN")

    def test_rendezvous_public(self) -> None:
        """
        Test the MSC4388 rendezvous endpoint, including:
            - Creating a session
            - Getting the data back
            - Updating the data
            - Deleting the data
            - Sequence token handling
        """
        # Discovery should return 200
        channel = self.make_request("GET", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body.get("create_available"))

        # We can post arbitrary data to the endpoint
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]
        self.assertGreater(channel.json_body["expires_in_ms"], 0)

        session_endpoint = self.rz_endpoint + f"/{rendezvous_id}"

        # We can get the data back
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )

        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")
        self.assertEqual(channel.json_body["sequence_token"], sequence_token)
        self.assertGreater(channel.json_body["expires_in_ms"], 0)

        # We can update the data
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": sequence_token, "data": "foo=baz"},
            access_token=None,
        )

        self.assertEqual(channel.code, 200)
        old_sequence_token = sequence_token
        new_sequence_token = channel.json_body["sequence_token"]
        self.assertNotEqual(new_sequence_token, old_sequence_token)

        # If we try to update it again with the old sequence token, it should fail
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn2"),
            {"sequence_token": old_sequence_token, "data": "bar=baz"},
            access_token=None,
        )

        self.assertEqual(channel.code, 409)
        self.assertEqual(channel.json_body["errcode"], self.concurrent_write_errcode)

        # We should get the updated data
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )

        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=baz")
        self.assertEqual(channel.json_body["sequence_token"], new_sequence_token)
        self.assertGreater(channel.json_body["expires_in_ms"], 0)

        # We can delete the data
        channel = self.make_request(
            "DELETE",
            session_endpoint,
            access_token=None,
        )

        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body, {})

        # If we try to get the data again, it should fail
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )

        self.assertEqual(channel.code, 404)
        self.assertEqual(channel.json_body["errcode"], "M_NOT_FOUND")

    def test_rendezvous_put_is_idempotent(self) -> None:
        """
        A PUT which reuses a transaction ID the server has already seen for the
        session is answered with the response recorded for the original
        request, without the payload being advanced. This lets clients safely
        retry a PUT whose response was lost.
        """
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        initial_sequence_token = channel.json_body["sequence_token"]
        session_endpoint = self.rz_endpoint + f"/{rendezvous_id}"

        # Perform an update.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": initial_sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        updated_sequence_token = channel.json_body["sequence_token"]

        # Replaying the same PUT with the same transaction ID should succeed
        # and return the same sequence token, without advancing the payload.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": initial_sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["sequence_token"], updated_sequence_token)

        # A transaction ID identifies a single send attempt rather than a
        # payload, so reusing it with different data replays the recorded
        # response and the new payload is not considered.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": updated_sequence_token, "data": "something=else"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["sequence_token"], updated_sequence_token)

        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=baz")
        self.assertEqual(channel.json_body["sequence_token"], updated_sequence_token)

        # A new transaction ID with a stale sequence token is rejected as a
        # concurrent write...
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn2"),
            {"sequence_token": initial_sequence_token, "data": "something=else"},
            access_token=None,
        )
        self.assertEqual(channel.code, 409)
        self.assertEqual(channel.json_body["errcode"], self.concurrent_write_errcode)

        # ...and retrying it gets the same error.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn2"),
            {"sequence_token": initial_sequence_token, "data": "something=else"},
            access_token=None,
        )
        self.assertEqual(channel.code, 409)
        self.assertEqual(channel.json_body["errcode"], self.concurrent_write_errcode)

        # The stored data should be unchanged.
        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=baz")
        self.assertEqual(channel.json_body["sequence_token"], updated_sequence_token)

        # A fresh transaction ID with the current sequence token is accepted.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn3"),
            {"sequence_token": updated_sequence_token, "data": "something=else"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertNotEqual(channel.json_body["sequence_token"], updated_sequence_token)

    def test_rendezvous_put_rejected_writes_are_not_recorded(self) -> None:
        """
        Only successful PUTs are recorded against their transaction ID, so a
        large number of rejected writes cannot push the record of a successful
        one out of the bounded per-session history and turn a legitimate retry
        into a spurious concurrent write error.
        """
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        initial_sequence_token = channel.json_body["sequence_token"]

        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": initial_sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        updated_sequence_token = channel.json_body["sequence_token"]

        # More rejected writes than the server remembers transactions for.
        for i in range(150):
            channel = self.make_request(
                "PUT",
                self.send_endpoint(rendezvous_id, f"rejected{i}"),
                {"sequence_token": initial_sequence_token, "data": "something=else"},
                access_token=None,
            )
            self.assertEqual(channel.code, 409)

        # The original PUT can still be retried idempotently.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": initial_sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["sequence_token"], updated_sequence_token)

    def test_rendezvous_put_transaction_id(self) -> None:
        """
        The transaction ID must be supplied in the path and comply with the
        opaque identifier grammar.
        """
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]

        # A PUT without a transaction ID is not a supported request.
        channel = self.make_request(
            "PUT",
            self.rz_endpoint + f"/{rendezvous_id}",
            {"sequence_token": sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 405)
        self.assertEqual(channel.json_body["errcode"], "M_UNRECOGNIZED")

        # Transaction IDs which don't comply with the opaque identifier grammar
        # are rejected.
        for invalid_txn_id in ("txn!1", "txn=1", "a" * 256, "txn%201"):
            channel = self.make_request(
                "PUT",
                self.send_endpoint(rendezvous_id, invalid_txn_id),
                {"sequence_token": sequence_token, "data": "foo=baz"},
                access_token=None,
            )
            self.assertEqual(channel.code, 400, invalid_txn_id)
            self.assertEqual(channel.json_body["errcode"], "M_INVALID_PARAM")

        # The payload should not have been updated by any of the above.
        channel = self.make_request(
            "GET",
            self.rz_endpoint + f"/{rendezvous_id}",
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")
        self.assertEqual(channel.json_body["sequence_token"], sequence_token)

        # Any transaction ID which does comply with the grammar is accepted,
        # including the maximum length and the full set of allowed characters.
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "Txn-1._~" + "a" * 247),
            {"sequence_token": sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

    @override_config({"rendezvous": {"mode": "authenticated"}})
    def test_rendezvous_requires_authentication(self) -> None:
        """
        Test the MSC4388 rendezvous endpoint when configured with the mode
        authenticated: discovery and creating a session require authentication,
        but using the session does not.

        The rest of the session lifecycle is covered by test_rendezvous_public.
        """
        self.setup_mock_oauth()
        alice_token = self.register_oauth_user("alice", "device1")

        # Discovery should say that we can't create a session without
        # authentication, rather than returning an error
        channel = self.make_request("GET", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertIs(channel.json_body.get("create_available"), False)

        # Creating a session should be forbidden without authentication
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

        # Discovery and creating a session should fail with an invalid token,
        # so that the client can tell that it needs to refresh its token
        channel = self.make_request(
            "GET", self.rz_endpoint, {}, access_token="invalid_token"
        )
        self.assertEqual(channel.code, 401)
        self.assertEqual(channel.json_body["errcode"], "M_UNKNOWN_TOKEN")

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token="invalid_token",
        )
        self.assertEqual(channel.code, 401)
        self.assertEqual(channel.json_body["errcode"], "M_UNKNOWN_TOKEN")

        # Discovery should succeed with authentication
        channel = self.make_request(
            "GET", self.rz_endpoint, {}, access_token=alice_token
        )
        self.assertEqual(channel.code, 200)
        self.assertTrue(channel.json_body.get("create_available"))

        # This should work as we are now authenticated
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=alice_token,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]

        # The other device can use the session without authentication
        channel = self.make_request(
            "GET",
            self.rz_endpoint + f"/{rendezvous_id}",
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")
        self.assertEqual(channel.json_body["sequence_token"], sequence_token)

    def test_expiration(self) -> None:
        """
        Test that entries are evicted after a TTL.
        """
        # Start a new session
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        session_endpoint = self.rz_endpoint + "/" + channel.json_body["id"]

        # Sanity check that we can get the data back
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")

        # Advance the clock, TTL of entries is 2 minutes
        self.reactor.advance(120)

        # Get the data back, it should be gone
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )
        self.assertEqual(channel.code, 404)

    @override_config({"rendezvous": {"session_ttl": "5m"}})
    def test_configured_ttl(self) -> None:
        """
        Test that sessions expire after the configured TTL.
        """
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["expires_in_ms"], 5 * 60 * 1000)
        session_endpoint = self.rz_endpoint + "/" + channel.json_body["id"]

        # The session is still there after the default TTL of 2 minutes...
        self.reactor.advance(120)
        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 200)
        # (allowing for the time taken by the requests)
        self.assertLessEqual(channel.json_body["expires_in_ms"], 3 * 60 * 1000)
        self.assertGreater(channel.json_body["expires_in_ms"], 3 * 60 * 1000 - 1000)

        # ...but is gone after the configured TTL of 5 minutes
        self.reactor.advance(180)
        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 404)

    def test_delete_expired(self) -> None:
        """
        Test that deleting a session which has expired, but has not yet been
        evicted, fails as if the session did not exist.
        """
        # Offset the session from the eviction interval (60 seconds), so that
        # it expires between two eviction runs
        self.reactor.advance(30)

        # Start a new session
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        session_endpoint = self.rz_endpoint + "/" + channel.json_body["id"]

        # Advance the clock to just before the TTL of entries (2 minutes). Any
        # overdue eviction run happens at the end of an advance, so it does so
        # while the session is still live.
        self.reactor.advance(119)

        # Then advance the clock to the TTL, which is before the next eviction
        # run
        self.reactor.advance(1)

        # Deleting the session should fail as it has expired
        channel = self.make_request(
            "DELETE",
            session_endpoint,
            access_token=None,
        )
        self.assertEqual(channel.code, 404)
        self.assertEqual(channel.json_body["errcode"], "M_NOT_FOUND")

    @override_config({"rendezvous": {"max_unauthenticated_sessions": 10}})
    def test_capacity(self) -> None:
        """
        Test that new sessions are refused while at capacity, rather than live
        sessions being evicted, and that capacity is freed up as sessions expire.
        """
        # Offset the sessions from the eviction interval (60 seconds), so that
        # they expire between two eviction runs
        self.reactor.advance(30)

        # Start a new session
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        session_endpoint = self.rz_endpoint + "/" + channel.json_body["id"]

        # Fill up the remaining capacity
        for _ in range(9):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=None,
            )
            self.assertEqual(channel.code, 200)

        # Further sessions are refused
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        # The first session is still there, even after the eviction has run
        self.reactor.advance(60)
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")

        # Deleting a session frees up capacity for a new one
        channel = self.make_request(
            "DELETE",
            session_endpoint,
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

        # Once the original sessions have expired, there is capacity for new
        # ones even though the eviction has not run since. The session created
        # after the delete is still live, so only 9 fit.
        self.reactor.advance(61)
        for _ in range(9):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=None,
            )
            self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 429)

    @override_config({"rendezvous": {"max_unauthenticated_sessions": 2}})
    def test_capacity_authenticated(self) -> None:
        """
        Test that sessions created with an access token do not count towards,
        and are not refused by, the unauthenticated session limit.
        """
        self.setup_mock_oauth()
        alice_token = self.register_oauth_user("alice", "device1")

        # Fill up the unauthenticated capacity
        for _ in range(2):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=None,
            )
            self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 429)

        # Authenticated sessions can still be created
        for _ in range(3):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=alice_token,
            )
            self.assertEqual(channel.code, 200)

    @override_config({"rendezvous": {"max_unauthenticated_sessions": 2}})
    def test_capacity_authenticated_first(self) -> None:
        """
        Test that sessions created with an access token do not take up the
        unauthenticated session capacity.
        """
        self.setup_mock_oauth()
        alice_token = self.register_oauth_user("alice", "device1")

        # Create more authenticated sessions than the unauthenticated limit
        for _ in range(3):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=alice_token,
            )
            self.assertEqual(channel.code, 200)

        # The full unauthenticated capacity is still available
        for _ in range(2):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=None,
            )
            self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 429)

    @override_config({"rendezvous": {"max_unauthenticated_sessions": 1}})
    def test_capacity_expired_before_eviction(self) -> None:
        """
        Test that a session which has expired but not yet been evicted is
        treated as gone: deleting it returns 404, and it does not take up
        capacity.
        """
        # Offset the session from the eviction interval (60 seconds), so that
        # it expires between two eviction runs
        self.reactor.advance(30)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        session_endpoint = self.rz_endpoint + "/" + channel.json_body["id"]

        # Let the session expire, but not be evicted. Deleting it fails, as it
        # no longer exists.
        self.reactor.advance(121)
        channel = self.make_request("DELETE", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 404)

        # The expired session does not take up capacity
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

    def test_data_type(self) -> None:
        """
        Test that the data field is restricted to string.
        """
        invalid_datas: list[Any] = [123214, ["asd"], {"asd": "asdsad"}, None]

        # We cannot post invalid non-string data field values to the endpoint
        for invalid_data in invalid_datas:
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": invalid_data},
                access_token=None,
            )
            self.assertEqual(channel.code, 400)
            self.assertEqual(channel.json_body["errcode"], "M_BAD_JSON")

        # Make a valid request
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "test"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]

        # We can't update the data with invalid data
        for i, invalid_data in enumerate(invalid_datas):
            channel = self.make_request(
                "PUT",
                self.send_endpoint(rendezvous_id, f"txn{i}"),
                {"sequence_token": sequence_token, "data": invalid_data},
                access_token=None,
            )
            self.assertEqual(channel.code, 400)
            self.assertEqual(channel.json_body["errcode"], "M_BAD_JSON")

    def test_invalid_body(self) -> None:
        """
        Test that a request body which is not JSON is rejected with M_NOT_JSON,
        and one which is JSON but has a required field missing is rejected with
        M_BAD_JSON.
        """
        channel = self.make_request(
            "POST", self.rz_endpoint, b"not json", access_token=None
        )
        self.assertEqual(channel.code, 400)
        self.assertEqual(channel.json_body["errcode"], "M_NOT_JSON")

        invalid_post_bodies: list[Any] = [{}, [], "data", {"data": 0}, {"data": {}}]
        for invalid_body in invalid_post_bodies:
            channel = self.make_request(
                "POST", self.rz_endpoint, json.dumps(invalid_body), access_token=None
            )
            self.assertEqual(channel.code, 400, invalid_body)
            self.assertEqual(channel.json_body["errcode"], "M_BAD_JSON")

        # Make a valid request
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "test"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]

        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            b"not json",
            access_token=None,
        )
        self.assertEqual(channel.code, 400)
        self.assertEqual(channel.json_body["errcode"], "M_NOT_JSON")

        invalid_put_bodies: list[Any] = [
            {"data": "test"},
            {"sequence_token": sequence_token},
            [],
            {"sequence_token": sequence_token, "data": 0},
            {"sequence_token": sequence_token, "data": {}},
            {"data": "test", "sequence_token": 0},
            {"data": "test", "sequence_token": {}},
        ]
        for i, invalid_body in enumerate(invalid_put_bodies):
            channel = self.make_request(
                "PUT",
                self.send_endpoint(rendezvous_id, f"txn{i + 2}"),
                json.dumps(invalid_body),
                access_token=None,
            )
            self.assertEqual(channel.code, 400, invalid_body)
            self.assertEqual(channel.json_body["errcode"], "M_BAD_JSON")

    def test_put_retry_does_not_validate_body(self) -> None:
        """
        Test that a PUT reusing the transaction ID of an earlier successful PUT
        gets the earlier response, without the request body being validated.
        """
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        initial_sequence_token = channel.json_body["sequence_token"]

        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": initial_sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        updated_sequence_token = channel.json_body["sequence_token"]

        # None of these would be accepted as a new request, but as retries
        # they get the earlier response.
        for body in (
            b"not json",
            {"data": "foo=baz"},
            {"sequence_token": initial_sequence_token, "data": "a" * 5000},
        ):
            channel = self.make_request(
                "PUT",
                self.send_endpoint(rendezvous_id, "txn1"),
                body,
                access_token=None,
            )
            self.assertEqual(channel.code, 200, body)
            self.assertEqual(
                channel.json_body["sequence_token"], updated_sequence_token
            )

        # The payload is unchanged.
        channel = self.make_request(
            "GET", self.rz_endpoint + f"/{rendezvous_id}", access_token=None
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=baz")
        self.assertEqual(channel.json_body["sequence_token"], updated_sequence_token)

    def test_max_length(self) -> None:
        """
        Test that the data max length is restricted.
        """
        too_long_data = "a" * 5000  # MSC4388 specifies 4KB max length

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": too_long_data},
            access_token=None,
        )
        self.assertEqual(channel.code, 413)
        self.assertEqual(channel.json_body["errcode"], "M_TOO_LARGE")

        # Make a valid request
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "test"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]

        # We can't update the data with invalid data
        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": sequence_token, "data": too_long_data},
            access_token=None,
        )
        self.assertEqual(channel.code, 413)
        self.assertEqual(channel.json_body["errcode"], "M_TOO_LARGE")

    @parameterized.expand(
        [
            ("Sec-Fetch-Dest", "document"),
            ("Sec-Fetch-Dest", "image"),
            ("Sec-Fetch-Dest", "iframe"),
            ("Sec-Fetch-Dest", "embed"),
            ("Sec-Fetch-Dest", "video"),
            ("Sec-Fetch-Mode", "navigate"),
            ("Sec-Fetch-User", "?1"),
            ("Sec-Fetch-Site", "none"),
        ]
    )
    def test_rendezvous_rejects_unsafe_get_requests(
        self, header_name: str, header_value: str
    ) -> None:
        """
        Tests that GET requests have the appropriate Sec-Fetch-* controls applied as per the MSC.
        The mode is set to `public` but this doesn't actually matter.
        """
        # We can post arbitrary data to the endpoint
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]

        session_endpoint = self.rz_endpoint + f"/{rendezvous_id}"

        # We can get the data back
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )

        self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
            custom_headers=[(header_name, header_value)],
        )
        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

    def test_rendezvous_allows_from_browser_fetch(self) -> None:
        """
        We check that the GET policy does allow for an expected browser fetch
        The mode is set to `public` but this doesn't actually matter.
        """
        # We can post arbitrary data to the endpoint
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]

        session_endpoint = self.rz_endpoint + f"/{rendezvous_id}"

        # We can get the data back
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
        )

        self.assertEqual(channel.code, 200)

        # Test for a typical browser fetch from a client hosted on a different origin
        channel = self.make_request(
            "GET",
            session_endpoint,
            access_token=None,
            custom_headers=[
                ("Sec-Fetch-Dest", "empty"),
                ("Sec-Fetch-Mode", "cors"),
                ("Sec-Fetch-Site", "cross-site"),
            ],
        )

        self.assertEqual(channel.code, 200)

    @override_config({"rc_rendezvous_create": {"per_second": 0.1, "burst_count": 2}})
    def test_create_ratelimited(self) -> None:
        """
        Test that creating a session is ratelimited, separately from other
        requests.
        """
        for _ in range(2):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=None,
            )
            self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        # Other requests are not affected
        channel = self.make_request("GET", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 200)

        # Once enough time has passed, a session can be created again
        self.reactor.advance(10)
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

    @override_config({"rc_rendezvous_create": {"per_second": 0.1, "burst_count": 2}})
    def test_create_ratelimited_per_user(self) -> None:
        """
        Test that creating a session with an access token is ratelimited by
        user, rather than by IP address.
        """
        self.setup_mock_oauth()
        alice_token = self.register_oauth_user("alice", "device1")
        bob_token = self.register_oauth_user("bob", "device1")

        for _ in range(2):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=alice_token,
            )
            self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=alice_token,
        )
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        # Another user from the same IP address is not affected
        for _ in range(2):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=bob_token,
            )
            self.assertEqual(channel.code, 200)

        # Nor is an unauthenticated request from the same IP address
        for _ in range(2):
            channel = self.make_request(
                "POST",
                self.rz_endpoint,
                {"data": "foo=bar"},
                access_token=None,
            )
            self.assertEqual(channel.code, 200)

        # Once enough time has passed, the user can create a session again
        self.reactor.advance(10)
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=alice_token,
        )
        self.assertEqual(channel.code, 200)

    @override_config({"rc_rendezvous_requests": {"per_second": 0.1, "burst_count": 4}})
    def test_requests_ratelimited(self) -> None:
        """
        Test that discovery, and receiving, sending and cancelling on a session
        share a ratelimit.
        """
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]
        session_endpoint = self.rz_endpoint + f"/{rendezvous_id}"

        # Use up the burst with one request to each endpoint
        channel = self.make_request("GET", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 200)

        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 200)

        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn1"),
            {"sequence_token": sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)
        sequence_token = channel.json_body["sequence_token"]

        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 200)

        # Now every one of them is ratelimited
        channel = self.make_request("GET", self.rz_endpoint, {}, access_token=None)
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        channel = self.make_request(
            "PUT",
            self.send_endpoint(rendezvous_id, "txn2"),
            {"sequence_token": sequence_token, "data": "foo=qux"},
            access_token=None,
        )
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        channel = self.make_request("DELETE", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 429)
        self.assertEqual(channel.json_body["errcode"], "M_LIMIT_EXCEEDED")

        # Creating a session is not affected
        channel = self.make_request(
            "POST",
            self.rz_endpoint,
            {"data": "foo=bar"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

        # Once enough time has passed, requests are accepted again, and the
        # ratelimited PUT did not change the payload
        self.reactor.advance(10)
        channel = self.make_request("GET", session_endpoint, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=baz")
        self.assertEqual(channel.json_body["sequence_token"], sequence_token)


class UnstableRendezvousServletTestCase(RendezvousServletTestCase):
    """
    Test the unstable MSC4388 rendezvous endpoints, which are retained for
    backwards compatibility.
    """

    rz_endpoint = UNSTABLE_ENDPOINT
    concurrent_write_errcode = "IO_ELEMENT_MSC4388_CONCURRENT_WRITE"


class RendezvousStableUnstableInteropTestCase(unittest.HomeserverTestCase):
    """
    Test that the stable and unstable MSC4388 rendezvous endpoints share
    sessions, so that a client using either can sign in with a client using the
    other.
    """

    servlets = [rendezvous.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["disable_registration"] = True
        config["matrix_authentication_service"] = MAS_CONFIG
        config["rendezvous"] = {"mode": "open"}
        return config

    @parameterized.expand(
        [
            ["stable_to_unstable", STABLE_ENDPOINT, UNSTABLE_ENDPOINT],
            ["unstable_to_stable", UNSTABLE_ENDPOINT, STABLE_ENDPOINT],
        ]
    )
    def test_shared_sessions(
        self, test_description: str, create_endpoint: str, other_endpoint: str
    ) -> None:
        channel = self.make_request(
            "POST", create_endpoint, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 200)
        rendezvous_id = channel.json_body["id"]
        sequence_token = channel.json_body["sequence_token"]

        # The session can be read on the other endpoint
        channel = self.make_request(
            "GET", f"{other_endpoint}/{rendezvous_id}", access_token=None
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=bar")

        # And sent to on the other endpoint
        channel = self.make_request(
            "PUT",
            f"{other_endpoint}/{rendezvous_id}/txn1",
            {"sequence_token": sequence_token, "data": "foo=baz"},
            access_token=None,
        )
        self.assertEqual(channel.code, 200)

        # With the new payload visible on the original endpoint
        channel = self.make_request(
            "GET", f"{create_endpoint}/{rendezvous_id}", access_token=None
        )
        self.assertEqual(channel.code, 200)
        self.assertEqual(channel.json_body["data"], "foo=baz")


class RendezvousDeprecatedExperimentalConfigTestCase(unittest.HomeserverTestCase):
    """
    Test that the deprecated `experimental_features.msc4388_*` options are still
    honoured when the stable options are not set.
    """

    servlets = [rendezvous.register_servlets]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config["disable_registration"] = True
        config["matrix_authentication_service"] = MAS_CONFIG
        return config

    @override_config({"experimental_features": {"msc4388_mode": "authenticated"}})
    def test_experimental_mode(self) -> None:
        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 403)
        self.assertEqual(channel.json_body["errcode"], "M_FORBIDDEN")

    @override_config({"experimental_features": {"msc4388_mode": "off"}})
    def test_experimental_mode_off(self) -> None:
        channel = self.make_request("GET", STABLE_ENDPOINT, {}, access_token=None)
        self.assertEqual(channel.code, 404)

    @override_config(
        {
            "rendezvous": {"mode": "authenticated"},
            "experimental_features": {"msc4388_mode": "open"},
        }
    )
    def test_stable_mode_takes_precedence(self) -> None:
        channel = self.make_request("GET", STABLE_ENDPOINT, {}, access_token=None)
        self.assertEqual(channel.code, 200)
        self.assertFalse(channel.json_body["create_available"])

    @override_config(
        {
            "experimental_features": {
                "msc4388_mode": "open",
                "msc4388_rc_create": {"per_second": 0.1, "burst_count": 1},
            }
        }
    )
    def test_experimental_ratelimit(self) -> None:
        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 200)
        channel = self.make_request(
            "POST", STABLE_ENDPOINT, {"data": "foo=bar"}, access_token=None
        )
        self.assertEqual(channel.code, 429)
