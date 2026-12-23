#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 New Vector, Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#
from http import HTTPStatus

from parameterized import parameterized

from twisted.internet.testing import MemoryReactor

import synapse.rest.admin
from synapse.api.constants import PresenceState
from synapse.api.errors import Codes
from synapse.rest.client import login, sync
from synapse.server import HomeServer
from synapse.types import UserID
from synapse.util.clock import Clock

from tests.rest.client.sliding_sync.test_sliding_sync import SlidingSyncBase


class SlidingSyncSetPresenceTestCase(SlidingSyncBase):
    """Tests for the `set_presence` parameter of the Sliding Sync API."""

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.presence_handler = hs.get_presence_handler()

        super().prepare(reactor, clock, hs)

        self.user_id = self.register_user("user1", "pass")
        self.user_tok = self.login(self.user_id, "pass")
        self.user = UserID.from_string(self.user_id)

    def test_set_presence_omitted(self) -> None:
        """
        Test that the user is marked as online when `set_presence` is omitted.
        """
        state = self.get_success(self.presence_handler.get_state(self.user))
        self.assertEqual(state.state, PresenceState.OFFLINE)

        self.do_sync({}, tok=self.user_tok)

        state = self.get_success(self.presence_handler.get_state(self.user))
        self.assertEqual(state.state, PresenceState.ONLINE)

    @parameterized.expand(
        [
            (PresenceState.ONLINE,),
            (PresenceState.UNAVAILABLE,),
            (PresenceState.OFFLINE,),
        ]
    )
    def test_set_presence(self, presence: str) -> None:
        """
        Test that the user's presence is set to the given `set_presence` value.
        """
        state = self.get_success(self.presence_handler.get_state(self.user))
        self.assertEqual(state.state, PresenceState.OFFLINE)

        self.do_sync({"set_presence": presence}, tok=self.user_tok)

        state = self.get_success(self.presence_handler.get_state(self.user))
        self.assertEqual(state.state, presence)

    def test_set_presence_unknown(self) -> None:
        """
        Test that an unknown `set_presence` value is rejected.
        """
        channel = self.make_sync_request({"set_presence": "busy"}, tok=self.user_tok)
        self.assertEqual(channel.code, HTTPStatus.BAD_REQUEST, channel.json_body)
        self.assertEqual(
            channel.json_body["errcode"], Codes.INVALID_PARAM, channel.json_body
        )
