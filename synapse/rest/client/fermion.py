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

"""Client endpoints of the experimental fermion arbiter. See
`synapse.handlers.fermion_arbiter` for what the arbiter does."""

import logging
import urllib.parse
from typing import TYPE_CHECKING

from synapse.api.errors import (
    Codes,
    HttpResponseException,
    RequestSendFailed,
    SynapseError,
)
from synapse.api.urls import FEDERATION_UNSTABLE_PREFIX
from synapse.handlers.fermion_arbiter import (
    MAX_WITNESS_STATEMENT_LENGTH,
    check_room_id,
)
from synapse.http import servlet
from synapse.http.server import HttpServer
from synapse.http.servlet import (
    assert_params_in_dict,
    parse_integer,
    parse_json_object_from_request,
    parse_string,
)
from synapse.http.site import SynapseRequest
from synapse.types import JsonDict
from synapse.util.retryutils import NotRetryingDestination
from synapse.util.stringutils import parse_and_validate_server_name

from ._base import client_patterns

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)


def _federation_path(room_id: str) -> str:
    """The path of a room's commits on its arbiter's federation API."""
    return (
        FEDERATION_UNSTABLE_PREFIX
        + "/org.matrix.experimental.fermion.v1/rooms/"
        + urllib.parse.quote(room_id, safe="")
        + "/commits"
    )


def _parse_arbiter(arbiter: object) -> str:
    """Validate the server that a client names as a room's arbiter.

    Raises:
        SynapseError: (400) if it is not a valid server name.
    """
    try:
        if not isinstance(arbiter, str):
            raise ValueError("not a string")
        parse_and_validate_server_name(arbiter)
    except ValueError:
        raise SynapseError(400, "'arbiter' must be a server name", Codes.INVALID_PARAM)
    return arbiter


class FermionArbiterCommitsServlet(servlet.RestServlet):
    """Reports a commit to a room's arbiter, and reads the arbiter's rulings.

    The client names the arbiter, as only the room's members know which
    server it is. If it is this server, the request is answered here.
    Otherwise it is relayed to the arbiter over federation and the answer,
    or the arbiter's error, is passed back.

    POST /_matrix/client/unstable/org.matrix.experimental.fermion.v1/rooms/{roomId}/commits
    {
        "arbiter": "example.org",
        "base": "<name of the epoch the commit is built on>",
        "epoch": "<name of the epoch the commit starts>",
        "vanilla_mls": true,            // only if the arbiter is the room's log
        "commit": "<base64 MLS message>"  // only with `vanilla_mls`
    }

    HTTP/1.1 200 OK
    { "ruling": { ... } }   // or { "tip": "<name>" } if a log refused the base

    GET /_matrix/client/unstable/org.matrix.experimental.fermion.v1/rooms/{roomId}/commits?arbiter=example.org[&since=<index>]

    HTTP/1.1 200 OK
    { "rulings": [ ... ], "commits": { "<name>": "<base64 MLS message>" } }
    """

    PATTERNS = client_patterns(
        "/org.matrix.experimental.fermion.v1/rooms/(?P<room_id>[^/]*)/commits$",
        releases=(),
        unstable=True,
    )
    CATEGORY = "Encryption requests"

    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self._server_name = hs.hostname
        self._auth = hs.get_auth()
        self._arbiter = hs.get_fermion_arbiter_handler()
        self._federation_client = hs.get_federation_http_client()

    async def on_POST(
        self, request: SynapseRequest, room_id: str
    ) -> tuple[int, JsonDict]:
        requester = await self._auth.get_user_by_req(request)
        check_room_id(room_id)
        body = parse_json_object_from_request(request)
        assert_params_in_dict(body, ("arbiter",))
        arbiter = _parse_arbiter(body.pop("arbiter"))
        # So that a remote arbiter knows the user behind the report, as it
        # knows the server.
        body["sender"] = requester.user.to_string()

        if arbiter == self._server_name:
            return 200, await self._arbiter.submit(room_id, body, self._server_name)
        try:
            return 200, await self._federation_client.put_json(
                arbiter, _federation_path(room_id), data=body
            )
        except HttpResponseException as e:
            # The arbiter's refusal is for the client to act on.
            raise e.to_synapse_error()
        except (RequestSendFailed, NotRetryingDestination):
            raise SynapseError(502, "Failed to reach the arbiter")

    async def on_GET(
        self, request: SynapseRequest, room_id: str
    ) -> tuple[int, JsonDict]:
        await self._auth.get_user_by_req(request)
        check_room_id(room_id)
        arbiter = _parse_arbiter(parse_string(request, "arbiter", required=True))
        # Negative so that a client can ask for the log from its start,
        # whose first index is zero, with `since=-1`.
        since = parse_integer(request, "since", negative=True)

        if arbiter == self._server_name:
            return 200, await self._arbiter.get_rulings(room_id, since)
        try:
            return 200, await self._federation_client.get_json(
                arbiter,
                _federation_path(room_id),
                args={"since": str(since)} if since is not None else None,
            )
        except HttpResponseException as e:
            raise e.to_synapse_error()
        except (RequestSendFailed, NotRetryingDestination):
            raise SynapseError(502, "Failed to reach the arbiter")


class WitnessServlet(servlet.RestServlet):
    """Has this server witness that the requesting session, logged in now,
    made a statement. See `FermionArbiterHandler.witness`.

    POST /_matrix/client/unstable/org.matrix.experimental.hadron.v1/witness
    { "statement": "<string>" }

    HTTP/1.1 200 OK
    {
        "witness": {
            "user_id": "@alice:example.org",
            "statement": "<string>",
            "index": 3,
            "ts": 1700000000000,
            "signatures": { "example.org": { "ed25519:a_key": "..." } }
        }
    }
    """

    PATTERNS = client_patterns(
        "/org.matrix.experimental.hadron.v1/witness$", releases=(), unstable=True
    )
    CATEGORY = "Encryption requests"

    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self._auth = hs.get_auth()
        self._arbiter = hs.get_fermion_arbiter_handler()

    async def on_POST(self, request: SynapseRequest) -> tuple[int, JsonDict]:
        requester = await self._auth.get_user_by_req(request)
        body = parse_json_object_from_request(request)
        statement = body.get("statement")
        if (
            not isinstance(statement, str)
            or len(statement) > MAX_WITNESS_STATEMENT_LENGTH
        ):
            raise SynapseError(
                400,
                f"'statement' must be a string of at most {MAX_WITNESS_STATEMENT_LENGTH} characters",
                Codes.INVALID_PARAM,
            )
        witness = await self._arbiter.witness(requester.user.to_string(), statement)
        return 200, {"witness": witness}


def register_servlets(hs: "HomeServer", http_server: HttpServer) -> None:
    if hs.config.experimental.fermion_arbiter_enabled:
        FermionArbiterCommitsServlet(hs).register(http_server)
        WitnessServlet(hs).register(http_server)
