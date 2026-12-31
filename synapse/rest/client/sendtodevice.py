#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2016 OpenMarket Ltd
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

import hashlib
import logging
from typing import TYPE_CHECKING

from canonicaljson import encode_canonical_json
from unpaddedbase64 import encode_base64

from synapse.api.errors import Codes, SynapseError
from synapse.http import servlet
from synapse.http.server import HttpServer
from synapse.http.servlet import assert_params_in_dict, parse_json_object_from_request
from synapse.http.site import SynapseRequest
from synapse.logging.opentracing import set_tag
from synapse.rest.client.transactions import HttpTransactionCache
from synapse.types import JsonDict, Requester
from synapse.util.caches.lrucache import LruCache

from ._base import client_patterns

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

# The errcode of a shared-content request whose `recipients.base` is not a
# set this server holds for the sending device. The client recovers by
# resending the full recipient list.
UNKNOWN_RECIPIENT_SET = "ORG.MATRIX.EXPERIMENTAL.UNKNOWN_RECIPIENT_SET"

# How many `(user_id, device_id)` pairs the recipient set cache holds across
# all of its sets. The cache is only an optimisation (a miss costs the client
# one resend of its full list), so this bounds memory rather than tracking
# any usage figure: at roughly 100 bytes a pair it is a few tens of MB.
RECIPIENT_SET_CACHE_PAIRS = 200_000

RecipientSet = frozenset[tuple[str, str]]


def recipient_set_hash(recipients: RecipientSet) -> str:
    """The name of a recipient set, as clients compute it for
    `recipients.base`.

    Returns:
        The unpadded base64 of the SHA-256 of the canonical JSON of the
        sorted list of `[user_id, device_id]` pairs.
    """
    pairs = [list(pair) for pair in sorted(recipients)]
    return encode_base64(hashlib.sha256(encode_canonical_json(pairs)).digest())


def _parse_pairs(value: object, name: str) -> RecipientSet:
    """Validate `value` as a JSON list of `[user_id, device_id]` pairs.

    Args:
        value: The untrusted value from the request body.
        name: The field's name, for the error message.

    Raises:
        SynapseError: (400) if it is anything else.
    """
    if not isinstance(value, list) or not all(
        isinstance(pair, list)
        and len(pair) == 2
        and all(isinstance(part, str) for part in pair)
        for pair in value
    ):
        raise SynapseError(
            400,
            f"'{name}' must be a list of [user_id, device_id]",
            Codes.INVALID_PARAM,
        )
    return frozenset((user_id, device_id) for user_id, device_id in value)


class SendToDeviceRestServlet(servlet.RestServlet):
    PATTERNS = client_patterns(
        "/sendToDevice/(?P<message_type>[^/]*)/(?P<txn_id>[^/]*)$"
    )
    CATEGORY = "The to_device stream"

    def __init__(self, hs: "HomeServer"):
        super().__init__()
        self.hs = hs
        self.auth = hs.get_auth()
        self.txns = HttpTransactionCache(hs)
        self.device_message_handler = hs.get_device_message_handler()
        self._shared_enabled = hs.config.experimental.photon_shared_to_device_enabled
        # (user_id, device_id, set hash) -> set, for the sets each sending
        # device has addressed. This is soft state: a miss makes the client
        # resend its full list, so entries may be evicted, are lost on
        # restart, and are not shared between workers or listeners.
        self._recipient_sets: LruCache[tuple[str, str, str], RecipientSet] = LruCache(
            max_size=RECIPIENT_SET_CACHE_PAIRS,
            clock=hs.get_clock(),
            server_name=hs.hostname,
            cache_name="photon_recipient_sets",
            # At least one, so that empty sets are bounded too.
            size_callback=lambda recipients: max(len(recipients), 1),
        )

    async def on_PUT(
        self, request: SynapseRequest, message_type: str, txn_id: str
    ) -> tuple[int, JsonDict]:
        requester = await self.auth.get_user_by_req(request, allow_guest=True)
        set_tag("txn_id", txn_id)
        return await self.txns.fetch_or_execute_request(
            request,
            requester,
            self._put,
            request,
            requester,
            message_type,
        )

    async def _put(
        self,
        request: SynapseRequest,
        requester: Requester,
        message_type: str,
    ) -> tuple[int, JsonDict]:
        content = parse_json_object_from_request(request)
        if self._shared_enabled and "recipients" in content:
            messages = self._expand_shared(requester, content)
        else:
            assert_params_in_dict(content, ("messages",))
            messages = content["messages"]

        await self.device_message_handler.send_device_message(
            requester, message_type, messages
        )

        return 200, {}

    def _expand_shared(self, requester: Requester, body: JsonDict) -> JsonDict:
        """Expand a shared-content request body into ordinary `messages`.

        The body is `{"content": {...}, "recipients": {"base": <set hash>,
        "add": [[user_id, device_id], ...], "remove": [...]}}`, each member
        of `recipients` optional. The recipients are the set cached under
        `base` for the sending device (the empty set if there is no `base`),
        minus `remove`, plus `add`. The resulting set is cached under its own
        hash, so that the next request can name it as `base`.

        Args:
            requester: The sender, to whose device cached sets are private.
            body: The request body, which has a `recipients` member.

        Returns:
            A map from user ID to device ID to `content`, as `messages` in an
            ordinary request.

        Raises:
            SynapseError: (400) if the body is malformed, or with
                `UNKNOWN_RECIPIENT_SET` if `base` names no cached set.
        """
        recipients = body["recipients"]
        if "messages" in body or not isinstance(recipients, dict):
            raise SynapseError(
                400,
                "'recipients' must be an object, without 'messages'",
                Codes.INVALID_PARAM,
            )
        assert_params_in_dict(body, ("content",))
        if not isinstance(body["content"], dict):
            raise SynapseError(400, "'content' must be an object", Codes.INVALID_PARAM)

        owner = (requester.user.to_string(), requester.device_id or "")
        targets: RecipientSet = frozenset()
        base = recipients.get("base")
        if base is not None:
            if not isinstance(base, str):
                raise SynapseError(400, "'base' must be a string", Codes.INVALID_PARAM)
            cached = self._recipient_sets.get((*owner, base))
            if cached is None:
                raise SynapseError(
                    400,
                    "Unknown recipient set; send the full list",
                    UNKNOWN_RECIPIENT_SET,
                )
            targets = cached
        targets = (targets - _parse_pairs(recipients.get("remove", []), "remove")) | (
            _parse_pairs(recipients.get("add", []), "add")
        )
        self._recipient_sets.set((*owner, recipient_set_hash(targets)), targets)

        messages: dict[str, dict[str, JsonDict]] = {}
        for user_id, device_id in targets:
            messages.setdefault(user_id, {})[device_id] = body["content"]
        return messages


def register_servlets(hs: "HomeServer", http_server: HttpServer) -> None:
    SendToDeviceRestServlet(hs).register(http_server)
