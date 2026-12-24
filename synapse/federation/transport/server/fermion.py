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

"""Federation endpoints of the experimental fermion arbiter, to which the
homeservers of a room's members relay their requests. See
`synapse.handlers.fermion_arbiter` for what the arbiter does and
`synapse.rest.client.fermion` for the relay."""

from typing import TYPE_CHECKING

from synapse.api.urls import FEDERATION_UNSTABLE_PREFIX
from synapse.federation.transport.server._base import (
    Authenticator,
    BaseFederationServlet,
)
from synapse.handlers.fermion_arbiter import check_room_id
from synapse.http.servlet import parse_integer_from_args
from synapse.types import JsonDict
from synapse.util.ratelimitutils import FederationRateLimiter

if TYPE_CHECKING:
    from synapse.server import HomeServer


class FederationFermionArbiterCommitsServlet(BaseFederationServlet):
    """Rules on a commit reported by a member on the origin server (`PUT`,
    with the body of the client request less `arbiter`), and serves a room's
    rulings (`GET`, with the client request's `since`).

    Any server may ask about any room: the arbiter cannot know a room's
    members, and its answers grant nothing to those who are not.
    """

    PREFIX = FEDERATION_UNSTABLE_PREFIX
    PATH = "/org.matrix.experimental.fermion.v1/rooms/(?P<room_id>[^/]*)/commits"
    CATEGORY = "Federation requests"

    def __init__(
        self,
        hs: "HomeServer",
        authenticator: Authenticator,
        ratelimiter: FederationRateLimiter,
        server_name: str,
    ):
        super().__init__(hs, authenticator, ratelimiter, server_name)
        self._arbiter = hs.get_fermion_arbiter_handler()

    async def on_PUT(
        self,
        origin: str,
        content: JsonDict,
        query: dict[bytes, list[bytes]],
        room_id: str,
    ) -> tuple[int, JsonDict]:
        check_room_id(room_id)
        return 200, await self._arbiter.submit(room_id, content, origin)

    async def on_GET(
        self,
        origin: str,
        content: None,
        query: dict[bytes, list[bytes]],
        room_id: str,
    ) -> tuple[int, JsonDict]:
        check_room_id(room_id)
        since = parse_integer_from_args(query, "since", negative=True)
        return 200, await self._arbiter.get_rulings(room_id, since)


FERMION_ARBITER_SERVLET_CLASSES: tuple[type[BaseFederationServlet], ...] = (
    FederationFermionArbiterCommitsServlet,
)
