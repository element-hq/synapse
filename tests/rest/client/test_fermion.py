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

import hashlib
import urllib.parse
from unittest.mock import AsyncMock

from signedjson.key import get_verify_key
from signedjson.sign import verify_signed_json
from unpaddedbase64 import encode_base64

from twisted.internet import defer
from twisted.test.proto_helpers import MemoryReactor

from synapse.api.errors import Codes, HttpResponseException, RequestSendFailed
from synapse.handlers.fermion_arbiter import (
    LOG_RETENTION_MS,
    MAX_COMMIT_BYTES,
    MAX_NAME_LENGTH,
    FermionArbiterHandler,
    ruling_name,
)
from synapse.rest import admin
from synapse.rest.client import fermion, login, logout
from synapse.server import HomeServer
from synapse.types import JsonDict
from synapse.util.clock import Clock

from tests.unittest import FederatingHomeserverTestCase

ROOM = "/_matrix/client/unstable/org.matrix.experimental.fermion.v1/rooms/!r:test"
FED_ROOM = (
    "/_matrix/federation/unstable/org.matrix.experimental.fermion.v1/rooms/!r:test"
)


class FermionArbiterTestCase(FederatingHomeserverTestCase):
    """The arbiter signs a ruling, chained to the last by hash, on every
    commit that members report, and a member's server relays its requests to
    the room's arbiter."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        logout.register_servlets,
        fermion.register_servlets,
    ]

    def default_config(self) -> JsonDict:
        config = super().default_config()
        config.setdefault("experimental_features", {"fermion_arbiter_enabled": True})
        return config

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)
        self.hs = hs
        self.register_user("a", "pass")
        self.tok = self.login("a", "pass")

    def report(
        self,
        base: str,
        epoch: str,
        arbiter: str = "test",
        resolves: list[str] | None = None,
        vanilla_mls: bool = False,
        commit: str | None = None,
    ) -> JsonDict:
        """The body of a client's report of a commit. Clients also send
        `resolves`, which the arbiter ignores."""
        report: JsonDict = {
            "arbiter": arbiter,
            "base": base,
            "epoch": epoch,
            "resolves": resolves or [],
        }
        if vanilla_mls:
            report["vanilla_mls"] = True
        if commit is not None:
            report["commit"] = commit
        return report

    def submit(
        self,
        base: str,
        epoch: str,
        vanilla_mls: bool = False,
        commit: str | None = None,
        arbiter: str = "test",
        resolves: list[str] | None = None,
    ) -> JsonDict:
        """Report a commit (see `report`) and return the arbiter's answer."""
        channel = self.make_request(
            "POST",
            ROOM + "/commits",
            content=self.report(base, epoch, arbiter, resolves, vanilla_mls, commit),
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        return channel.json_body

    def test_every_commit_gets_a_ruling_in_order(self) -> None:
        """Every commit reported gets a signed ruling with the next index,
        chained to the one before, and a commit reported twice gets the same
        ruling both times."""
        first = self.submit("e0", "e1")
        self.assertEqual(first["ruling"]["canonical"], "e1")
        self.assertEqual(first["ruling"]["index"], 0)
        verify_signed_json(
            first["ruling"], self.hs.hostname, get_verify_key(self.hs.signing_key)
        )

        # A concurrent commit on e0 is ruled too: the arbiter judges
        # nothing, it only says which it heard of first.
        second = self.submit("e0", "e1x")
        self.assertEqual(second["ruling"]["canonical"], "e1x")
        self.assertEqual(second["ruling"]["index"], 1)
        self.assertNotIn("prev", first["ruling"])
        self.assertEqual(second["ruling"]["prev"], ruling_name(first["ruling"]))
        # Unpadded, as the client (ruma's standard base64) computes it.
        self.assertNotIn("=", second["ruling"]["prev"])

        # Reported again (a retry), a commit gets the ruling it has.
        self.assertEqual(self.submit("e0", "e1"), first)
        third = self.submit("e1", "e2", resolves=["e1x"])
        self.assertEqual(third["ruling"]["index"], 2)
        self.assertEqual(third["ruling"]["prev"], ruling_name(second["ruling"]))

    def blob(self, label: str) -> tuple[str, str]:
        """A vanilla-MLS entry: its name (the hash of its bytes) and the
        bytes, base64."""
        data = label.encode()
        return encode_base64(hashlib.sha256(data).digest()), encode_base64(data)

    def submit_vanilla(self, base: str, label: str) -> JsonDict:
        """Report the commit `blob(label)` to a room that keeps a log."""
        name, commit = self.blob(label)
        return self.submit(base, name, vanilla_mls=True, commit=commit)

    def test_a_vanilla_mls_room_is_a_log_of_blobs(self) -> None:
        """A log accepts a commit built on any entry it holds, refuses one
        built on anything else, and serves its entries by index."""
        first = self.submit_vanilla("!r:test", "c1")
        self.assertEqual(first["ruling"]["base"], "!r:test")
        second = self.submit_vanilla(self.blob("c1")[0], "c2")
        self.assertEqual(second["ruling"]["index"], 1)
        # Built on an entry the log holds, if not the tip: accepted. The
        # members skip it; the arbiter cannot tell.
        stale = self.submit_vanilla(self.blob("c1")[0], "c2x")
        self.assertEqual(stale["ruling"]["index"], 2)
        # Built on nothing the log holds: refused, the tip named.
        self.assertEqual(
            self.submit_vanilla("nowhere", "c3"), {"tip": self.blob("c2x")[0]}
        )
        # A retry of a logged commit is answered whatever the tip is now.
        self.assertEqual(self.submit_vanilla("!r:test", "c1"), first)

        # The log is served by index, blobs included.
        channel = self.make_request(
            "GET", ROOM + "/commits?arbiter=test&since=0", access_token=self.tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual([r["index"] for r in channel.json_body["rulings"]], [1, 2])
        self.assertEqual(
            channel.json_body["commits"],
            {
                self.blob("c2")[0]: self.blob("c2")[1],
                self.blob("c2x")[0]: self.blob("c2x")[1],
            },
        )
        # Without `since`, the latest rulings carry their blobs too.
        channel = self.make_request(
            "GET", ROOM + "/commits?arbiter=test", access_token=self.tok
        )
        self.assertEqual(len(channel.json_body["rulings"]), 3)
        self.assertEqual(len(channel.json_body["commits"]), 3)
        # Relayed with `since`.
        client = self.hs.get_federation_http_client()
        client.get_json = AsyncMock(return_value={"rulings": []})  # type: ignore[method-assign]
        self.make_request(
            "GET", ROOM + "/commits?arbiter=other&since=5", access_token=self.tok
        )
        self.assertEqual(client.get_json.call_args.kwargs["args"], {"since": "5"})
        # And answered over federation.
        channel = self.make_signed_federation_request(
            "GET", FED_ROOM + "/commits?since=1"
        )
        self.assertEqual([r["index"] for r in channel.json_body["rulings"]], [2])

    def test_a_vanilla_mls_blob_is_checked_and_forgotten_in_time(self) -> None:
        """A log only accepts a commit that is base64, within the size limit
        and named by its hash, and drops entries past the retention period."""
        name, commit = self.blob("c1")
        for bad in (
            {},
            {"commit": 1},
            {"commit": "not base64!"},
            {"commit": commit, "epoch": "someothername"},
            {"commit": encode_base64(b"x" * (MAX_COMMIT_BYTES + 1))},
        ):
            channel = self.make_request(
                "POST",
                ROOM + "/commits",
                content={**self.report("!r:test", name, vanilla_mls=True), **bad},
                access_token=self.tok,
            )
            self.assertIn(channel.code, (400, 413), (bad, channel.json_body))
        self.submit_vanilla("!r:test", "c1")
        self.reactor.advance(LOG_RETENTION_MS / 1000 + 1)
        # Logging the next entry prunes the first: it can no longer be a base.
        self.submit_vanilla(name, "c2")
        self.assertEqual(self.submit_vanilla(name, "c3"), {"tip": self.blob("c2")[0]})
        channel = self.make_request(
            "GET", ROOM + "/commits?arbiter=test&since=-1", access_token=self.tok
        )
        self.assertEqual([r["index"] for r in channel.json_body["rulings"]], [1])

    def test_the_latest_rulings_are_served(self) -> None:
        """Without `since`, the latest few rulings are served: locally, over
        federation, and relayed to another server's arbiter."""
        rulings = [self.submit("e%d" % i, "e%d" % (i + 1))["ruling"] for i in range(10)]
        channel = self.make_request(
            "GET", ROOM + "/commits?arbiter=test", access_token=self.tok
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["rulings"], rulings[-8:])
        # Over federation, and relayed.
        channel = self.make_signed_federation_request("GET", FED_ROOM + "/commits")
        self.assertEqual(channel.json_body["rulings"], rulings[-8:])
        client = self.hs.get_federation_http_client()
        client.get_json = AsyncMock(return_value={"rulings": []})  # type: ignore[method-assign]
        channel = self.make_request(
            "GET", ROOM + "/commits?arbiter=other", access_token=self.tok
        )
        self.assertEqual(channel.json_body, {"rulings": []})
        self.assertEqual(client.get_json.call_args.args[0], "other")
        channel = self.make_request("GET", ROOM + "/commits", access_token=self.tok)
        self.assertEqual(channel.code, 400)

    def test_rulings_survive_a_restart(self) -> None:
        """A handler with an empty cache continues the room's chain."""
        first = self.submit("e0", "e1")
        restarted = FermionArbiterHandler(self.hs)
        again = self.get_success(
            restarted.submit("!r:test", self.report("e0", "e1"), "test")
        )
        self.assertEqual(again, first)
        second = self.get_success(
            restarted.submit("!r:test", self.report("e1", "e2"), "test")
        )
        self.assertEqual(second["ruling"]["index"], 1)
        self.assertEqual(second["ruling"]["prev"], ruling_name(first["ruling"]))
        # Another restart reads the ruling back.
        answer = self.get_success(
            FermionArbiterHandler(self.hs).get_rulings("!r:test", None)
        )
        self.assertEqual(answer["rulings"], [first["ruling"], second["ruling"]])

    def test_over_federation(self) -> None:
        """We rule on what other servers relay to us, and relay our users'
        reports to other servers' arbiters, passing back what they say."""
        # Another server's member reports to us, the arbiter.
        channel = self.make_signed_federation_request(
            "PUT",
            FED_ROOM + "/commits",
            content={**self.report("e0", "e1"), "sender": "@b:other"},
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(channel.json_body["ruling"]["canonical"], "e1")

        # Our member reports to another server's arbiter: relayed, with the
        # sender filled in.
        client = self.hs.get_federation_http_client()
        client.put_json = AsyncMock(return_value={"ruling": None})  # type: ignore[method-assign]
        self.assertEqual(self.submit("x0", "x1", arbiter="other"), {"ruling": None})
        destination, path = client.put_json.call_args.args
        self.assertEqual(destination, "other")
        self.assertEqual(path, FED_ROOM.replace("!r:test", "%21r%3Atest") + "/commits")
        body = client.put_json.call_args.kwargs["data"]
        self.assertEqual(body["sender"], "@a:test")
        self.assertNotIn("arbiter", body)

        # The arbiter's refusal reaches the client as it is, and its absence
        # as a gateway error.
        client.put_json = AsyncMock(  # type: ignore[method-assign]
            side_effect=HttpResponseException(
                413, "Too large", b'{"errcode": "M_TOO_LARGE", "error": "big"}'
            )
        )
        channel = self.make_request(
            "POST",
            ROOM + "/commits",
            content=self.report("x0", "x1", arbiter="other"),
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 413, channel.json_body)
        self.assertEqual(channel.json_body["errcode"], Codes.TOO_LARGE)
        client.put_json = AsyncMock(  # type: ignore[method-assign]
            side_effect=RequestSendFailed(Exception("down"), can_retry=True)
        )
        channel = self.make_request(
            "POST",
            ROOM + "/commits",
            content=self.report("x0", "x1", arbiter="other"),
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 502, channel.json_body)

    def test_the_relay_only_reaches_the_fermion_path_of_a_server(self) -> None:
        """A client cannot steer the relay to another path or host: the room
        ID must be a room ID and is re-encoded into the outbound path, and
        the arbiter must be a server name."""
        client = self.hs.get_federation_http_client()
        client.put_json = AsyncMock(return_value={"ruling": None})  # type: ignore[method-assign]
        prefix = "/_matrix/client/unstable/org.matrix.experimental.fermion.v1/rooms/"
        for bad_room in (
            "..%2F..%2Fv1%2Fsend%2Ftxn",
            "x",
            "%21r",
            "%21r:not%20a%20server",
        ):
            channel = self.make_request(
                "POST",
                prefix + bad_room + "/commits",
                content=self.report("e0", "e1", arbiter="other"),
                access_token=self.tok,
            )
            self.assertEqual(channel.code, 400, (bad_room, channel.json_body))
        for bad_arbiter in ("other/path", "other?x=1", "", "not a server", 7):
            channel = self.make_request(
                "POST",
                ROOM + "/commits",
                content={**self.report("e0", "e1"), "arbiter": bad_arbiter},
                access_token=self.tok,
            )
            self.assertEqual(channel.code, 400, (bad_arbiter, channel.json_body))
        client.put_json.assert_not_called()

        # A room id whose localpart holds a slash is a room id still; it
        # reaches the other server encoded.
        odd = "!a%2Fb%3Fc:test"
        channel = self.make_request(
            "POST",
            prefix + urllib.parse.quote(odd, safe="") + "/commits",
            content=self.report("e0", "e1", arbiter="other"),
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        _, path = client.put_json.call_args.args
        self.assertEqual(
            path,
            "/_matrix/federation/unstable/org.matrix.experimental.fermion.v1/rooms/"
            + urllib.parse.quote(odd, safe="")
            + "/commits",
        )

        # Over federation the room id is checked too.
        channel = self.make_signed_federation_request(
            "PUT",
            "/_matrix/federation/unstable/org.matrix.experimental.fermion.v1/rooms/x/commits",
            content=self.report("e0", "e1"),
        )
        self.assertEqual(channel.code, 400, channel.json_body)

    def test_bad_submissions(self) -> None:
        """A malformed or unauthenticated report gets no ruling."""
        for content in (
            {"base": "e0"},
            {"arbiter": "test", "base": "e0"},
            {"arbiter": "test", "base": "e0", "epoch": 1},
            {"arbiter": "test", "base": "e0", "epoch": "x" * (MAX_NAME_LENGTH + 1)},
            {"arbiter": "test", "base": "e0\0", "epoch": "e1"},
        ):
            channel = self.make_request(
                "POST", ROOM + "/commits", content=content, access_token=self.tok
            )
            self.assertEqual(channel.code, 400, content)
        channel = self.make_request("POST", ROOM + "/commits", content={})
        self.assertEqual(channel.code, 401)
        channel = self.make_request(
            "GET", ROOM + "/commits?arbiter=test", access_token=self.tok
        )
        self.assertEqual(channel.json_body, {"rulings": []})
        channel = self.make_signed_federation_request(
            "GET", FED_ROOM + "/commits?since=x"
        )
        self.assertEqual(channel.code, 400, channel.json_body)
        # Neither a position that the database could not compare with, nor
        # a room ID that it could not store.
        channel = self.make_request(
            "GET", ROOM + f"/commits?arbiter=test&since={2**63}", access_token=self.tok
        )
        self.assertEqual(channel.code, 400, channel.json_body)
        channel = self.make_request(
            "GET",
            ROOM.replace("!r", "!r%00") + "/commits?arbiter=test",
            access_token=self.tok,
        )
        self.assertEqual(channel.code, 400, channel.json_body)

    def test_concurrent_reports_of_a_commit_get_one_ruling(self) -> None:
        """A commit reported twice at once (a retry racing its first attempt)
        is ruled on once."""
        name, commit = self.blob("c1")
        report = self.report("!r:test", name, vanilla_mls=True, commit=commit)
        handler = self.hs.get_fermion_arbiter_handler()
        first = defer.ensureDeferred(handler.submit("!r:test", dict(report), "test"))
        second = defer.ensureDeferred(handler.submit("!r:test", dict(report), "test"))
        self.assertEqual(self.get_success(first), self.get_success(second))
        answer = self.get_success(handler.get_rulings("!r:test", -1))
        self.assertEqual(len(answer["rulings"]), 1)

    def test_a_witness_is_signed_counted_per_user_and_needs_a_session(self) -> None:
        """A witness is signed, counted per user, and only given to a session
        that is logged in."""
        path = "/_matrix/client/unstable/org.matrix.experimental.hadron.v1/witness"
        other = self.register_user("other", "pass")
        other_token = self.login("other", "pass")

        def ask(statement: object, token: str | None) -> tuple[int, JsonDict]:
            channel = self.make_request(
                "POST", path, {"statement": statement}, access_token=token
            )
            return channel.code, channel.json_body

        code, body = ask("hadron.leaf_link|a", self.tok)
        self.assertEqual(code, 200, body)
        first = body["witness"]
        self.assertEqual(first["user_id"], "@a:test")
        self.assertEqual(first["statement"], "hadron.leaf_link|a")
        verify_signed_json(first, self.hs.hostname, get_verify_key(self.hs.signing_key))
        # Counted per user: a later one is by a session logged in later.
        second = ask("hadron.leaf_link|b", self.tok)[1]["witness"]
        self.assertEqual(second["index"], first["index"] + 1)
        theirs = ask("hadron.leaf_link|a", other_token)[1]["witness"]
        self.assertEqual(theirs["user_id"], other)
        self.assertEqual(theirs["index"], 0)
        # Nothing for a session that is not logged in, or a long statement.
        self.assertEqual(ask("x", None)[0], 401)
        self.assertEqual(ask("x" * 600, self.tok)[0], 400)
        self.assertEqual(ask(7, self.tok)[0], 400)
        # A session that was logged out gets none.
        channel = self.make_request(
            "POST", "/_matrix/client/v3/logout", {}, access_token=other_token
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(ask("x", other_token)[0], 401)
