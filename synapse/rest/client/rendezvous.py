#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2022 The Matrix.org Foundation C.I.C.
# Copyright (C) 2023-2024 New Vector, Ltd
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

import logging
from http import HTTPStatus
from http.client import TEMPORARY_REDIRECT
from typing import TYPE_CHECKING, Any

from synapse.api.errors import Codes, SynapseError
from synapse.api.ratelimiting import Ratelimiter
from synapse.http.server import HttpServer, respond_with_redirect
from synapse.http.servlet import RestServlet
from synapse.http.site import SynapseRequest
from synapse.rest.client._base import client_patterns
from synapse.synapse_rust.types import Requester

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)


class MSC4108DelegationRendezvousServlet(RestServlet):
    PATTERNS = client_patterns(
        "/org.matrix.msc4108/rendezvous$", releases=[], v1=False, unstable=True
    )

    def __init__(self, hs: "HomeServer"):
        super().__init__()
        redirection_target: str | None = (
            hs.config.experimental.msc4108_delegation_endpoint
        )
        assert redirection_target is not None, (
            "Servlet is only registered if there is a delegation target"
        )
        self.endpoint = redirection_target.encode("utf-8")

    async def on_POST(self, request: SynapseRequest) -> None:
        respond_with_redirect(
            request, self.endpoint, statusCode=TEMPORARY_REDIRECT, cors=True
        )


class MSC4108RendezvousServlet(RestServlet):
    PATTERNS = client_patterns(
        "/org.matrix.msc4108/rendezvous$", releases=[], v1=False, unstable=True
    )

    def __init__(self, hs: "HomeServer") -> None:
        super().__init__()
        self._handler = hs.get_rendezvous_handler()
        # Requests to the session endpoints are ratelimited separately, by
        # `MSC4108RendezvousSessionResource`.
        self._create_ratelimiter = Ratelimiter(
            store=hs.get_datastores().main,
            clock=hs.get_clock(),
            cfg=hs.config.experimental.msc4108_rc_create,
        )

    async def on_POST(self, request: SynapseRequest) -> None:
        # The endpoint is unauthenticated, so is ratelimited by client IP address.
        await self._create_ratelimiter.ratelimit(None, request.getClientAddress().host)
        self._handler.handle_post(request)


class CreateRendezvousServlet(RestServlet):
    """Discover whether a rendezvous session can be created, and create one, as
    per MSC4388.
    """

    PATTERNS = client_patterns("/rendezvous$", releases=("v1",), unstable=False)
    CATEGORY = "Client API requests"

    def __init__(
        self,
        hs: "HomeServer",
        create_ratelimiter: Ratelimiter,
        requests_ratelimiter: Ratelimiter,
    ) -> None:
        super().__init__()
        self._handler = hs.get_msc4388_rendezvous_handler()
        self.auth = hs.get_auth()
        self.require_authentication = hs.config.rendezvous.requires_authentication
        self._create_ratelimiter = create_ratelimiter
        self._requests_ratelimiter = requests_ratelimiter

    async def _get_requester(self, request: SynapseRequest) -> Requester | None:
        """Get the requester, or None if the request is to be treated as
        unauthenticated: no access token was supplied, or it is that of a guest.

        An access token which is supplied must be valid, even if authentication
        is not required: the MSC requires that an invalid or expired token gets
        the usual error response, rather than the request being treated as
        unauthenticated, so that the client can tell that its token needs
        refreshing rather than that server policy does not permit it to create
        a session.

        Anyone can become a guest, so a guest is treated in the same way as a
        requester without an access token: they can only create a session if
        authentication is not required, and are subject to the limits on
        unauthenticated sessions.
        """
        # This will raise if the token is invalid or needs a refresh
        requester = await self.auth.get_optional_user_by_req(request, allow_guest=True)
        if requester is not None and requester.is_guest:
            return None
        return requester

    def _can_create(self, requester: Requester | None) -> bool:
        """Whether server policy permits the requester to create a session."""
        return requester is not None or not self.require_authentication

    async def on_GET(self, request: SynapseRequest) -> tuple[int, Any]:
        await self._requests_ratelimiter.ratelimit(
            None, request.getClientAddress().host
        )
        # A requester which is not permitted to create a session is told so in
        # the response, rather than by an error.
        requester = await self._get_requester(request)
        return HTTPStatus.OK, {"create_available": self._can_create(requester)}

    async def on_POST(self, request: SynapseRequest) -> tuple[int, Any]:
        requester = await self._get_requester(request)

        # Apply rate limiting based on whether the requester is authenticated or
        # not. For unauthenticated requests, rate limiting is applied based on
        # the client's IP address.
        if requester:
            await self._create_ratelimiter.ratelimit(requester)
        else:
            await self._create_ratelimiter.ratelimit(
                None, request.getClientAddress().host
            )

        if not self._can_create(requester):
            raise SynapseError(
                HTTPStatus.FORBIDDEN,
                "Authentication is required to create a rendezvous session",
                Codes.FORBIDDEN,
            )
        return self._handler.handle_post(request, requester is not None)


class RendezvousSessionServlet(RestServlet):
    """Receive a payload from, or cancel, a rendezvous session, as per MSC4388."""

    PATTERNS = client_patterns(
        "/rendezvous/(?P<rendezvous_id>[^/]+)$", releases=("v1",), unstable=False
    )
    CATEGORY = "Client API requests"

    def __init__(self, hs: "HomeServer", requests_ratelimiter: Ratelimiter) -> None:
        super().__init__()
        self._handler = hs.get_msc4388_rendezvous_handler()
        self._requests_ratelimiter = requests_ratelimiter

    async def on_GET(
        self, request: SynapseRequest, rendezvous_id: str
    ) -> tuple[int, Any]:
        await self._requests_ratelimiter.ratelimit(
            None, request.getClientAddress().host
        )
        return self._handler.handle_get(rendezvous_id, request)

    async def on_DELETE(
        self, request: SynapseRequest, rendezvous_id: str
    ) -> tuple[int, Any]:
        await self._requests_ratelimiter.ratelimit(
            None, request.getClientAddress().host
        )
        return self._handler.handle_delete(rendezvous_id)


class SendRendezvousServlet(RestServlet):
    """Send a payload to a rendezvous session, as per MSC4388.

    The transaction ID in the path is used by the server to make retries of a
    send idempotent: repeating a request with the same transaction ID returns
    the response recorded for the original request.
    """

    PATTERNS = client_patterns(
        "/rendezvous/(?P<rendezvous_id>[^/]+)/(?P<txn_id>[^/]+)$",
        releases=("v1",),
        unstable=False,
    )
    CATEGORY = "Client API requests"

    # Whether this servlet serves the unstable endpoint, which returns the
    # unstable error code for a concurrent write.
    UNSTABLE = False

    def __init__(self, hs: "HomeServer", requests_ratelimiter: Ratelimiter) -> None:
        super().__init__()
        self._handler = hs.get_msc4388_rendezvous_handler()
        self._requests_ratelimiter = requests_ratelimiter

    async def on_PUT(
        self, request: SynapseRequest, rendezvous_id: str, txn_id: str
    ) -> tuple[int, Any]:
        await self._requests_ratelimiter.ratelimit(
            None, request.getClientAddress().host
        )
        return self._handler.handle_put(
            rendezvous_id, txn_id, request, unstable=self.UNSTABLE
        )


# The unstable endpoints from MSC4388 are retained for backwards compatibility
# with clients that don't yet support the stable endpoints. They share sessions
# with the stable endpoints, so that a client using either can sign in with a
# client using the other.
#
# TODO: Remove these once enough of the client ecosystem supports the stable
# endpoints. See https://github.com/element-hq/synapse/issues/19433


class UnstableCreateRendezvousServlet(CreateRendezvousServlet):
    PATTERNS = client_patterns(
        "/io.element.msc4388/rendezvous$", releases=(), unstable=True
    )


class UnstableRendezvousSessionServlet(RendezvousSessionServlet):
    PATTERNS = client_patterns(
        "/io.element.msc4388/rendezvous/(?P<rendezvous_id>[^/]+)$",
        releases=(),
        unstable=True,
    )


class UnstableSendRendezvousServlet(SendRendezvousServlet):
    PATTERNS = client_patterns(
        "/io.element.msc4388/rendezvous/(?P<rendezvous_id>[^/]+)/(?P<txn_id>[^/]+)$",
        releases=(),
        unstable=True,
    )
    UNSTABLE = True


def register_servlets(hs: "HomeServer", http_server: HttpServer) -> None:
    if hs.config.experimental.msc4108_enabled:
        MSC4108RendezvousServlet(hs).register(http_server)

    if hs.config.experimental.msc4108_delegation_endpoint is not None:
        MSC4108DelegationRendezvousServlet(hs).register(http_server)

    if hs.config.rendezvous.enabled:
        # The rendezvous endpoints are ratelimited by client IP address, with
        # the ratelimiters shared between the servlets, and between the stable
        # and unstable endpoints.
        create_ratelimiter = Ratelimiter(
            store=hs.get_datastores().main,
            clock=hs.get_clock(),
            cfg=hs.config.ratelimiting.rc_rendezvous_create,
        )
        requests_ratelimiter = Ratelimiter(
            store=hs.get_datastores().main,
            clock=hs.get_clock(),
            cfg=hs.config.ratelimiting.rc_rendezvous_requests,
        )
        for create_servlet, session_servlet, send_servlet in (
            (CreateRendezvousServlet, RendezvousSessionServlet, SendRendezvousServlet),
            (
                UnstableCreateRendezvousServlet,
                UnstableRendezvousSessionServlet,
                UnstableSendRendezvousServlet,
            ),
        ):
            create_servlet(hs, create_ratelimiter, requests_ratelimiter).register(
                http_server
            )
            session_servlet(hs, requests_ratelimiter).register(http_server)
            send_servlet(hs, requests_ratelimiter).register(http_server)
