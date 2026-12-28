#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2024 New Vector, Ltd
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

import logging
from typing import TYPE_CHECKING

from synapse.api.errors import UnrecognizedRequestError
from synapse.api.ratelimiting import Ratelimiter
from synapse.http.server import DirectServeJsonResource
from synapse.http.site import SynapseRequest

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)


class MSC4108RendezvousSessionResource(DirectServeJsonResource):
    isLeaf = True

    def __init__(self, hs: "HomeServer") -> None:
        super().__init__(clock=hs.get_clock())
        self._handler = hs.get_rendezvous_handler()
        # Creating a session is ratelimited separately, by
        # `MSC4108RendezvousServlet`.
        self._requests_ratelimiter = Ratelimiter(
            store=hs.get_datastores().main,
            clock=hs.get_clock(),
            cfg=hs.config.experimental.msc4108_rc_requests,
        )

    async def _prepare(self, request: SynapseRequest) -> str:
        """Ratelimit the request, and return the session ID from its path."""
        # The endpoints are unauthenticated, so are ratelimited by client IP
        # address.
        await self._requests_ratelimiter.ratelimit(
            None, request.getClientAddress().host
        )

        postpath: list[bytes] = request.postpath  # type: ignore
        if len(postpath) != 1:
            raise UnrecognizedRequestError()
        return postpath[0].decode("ascii")

    async def _async_render_GET(self, request: SynapseRequest) -> None:
        session_id = await self._prepare(request)
        self._handler.handle_get(request, session_id)

    async def _async_render_PUT(self, request: SynapseRequest) -> None:
        session_id = await self._prepare(request)
        self._handler.handle_put(request, session_id)

    async def _async_render_DELETE(self, request: SynapseRequest) -> None:
        session_id = await self._prepare(request)
        self._handler.handle_delete(request, session_id)
