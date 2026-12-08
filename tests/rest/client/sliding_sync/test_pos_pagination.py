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
import urllib.parse

from twisted.internet.testing import MemoryReactor

import synapse.rest.admin
from synapse.api.constants import EventTypes, RelationTypes
from synapse.rest.client import login, relations, room, sync
from synapse.server import HomeServer
from synapse.util.clock import Clock

from tests.rest.client.sliding_sync.test_sliding_sync import SlidingSyncBase


class SlidingSyncPosPaginationTestCase(SlidingSyncBase):
    """
    Tests that a Sliding Sync `pos` can be used as a pagination token in the
    `/messages` and `/relations` APIs.
    """

    servlets = [
        synapse.rest.admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
        relations.register_servlets,
        sync.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        super().prepare(reactor, clock, hs)

        self.user_id = self.register_user("user1", "pass")
        self.user_tok = self.login(self.user_id, "pass")
        self.room_id = self.helper.create_room_as(self.user_id, tok=self.user_tok)

    def _get_pos(self) -> str:
        sync_body = {
            "lists": {
                "foo-list": {
                    "ranges": [[0, 0]],
                    "required_state": [],
                    "timeline_limit": 0,
                }
            }
        }
        _, pos = self.do_sync(sync_body, tok=self.user_tok)
        return pos

    def test_messages_from_pos(self) -> None:
        """
        Test that a `pos` can be used as the `from` token in `/messages`.
        """
        before_event_id = self.helper.send(self.room_id, "before", tok=self.user_tok)[
            "event_id"
        ]
        pos = self._get_pos()
        after_event_id = self.helper.send(self.room_id, "after", tok=self.user_tok)[
            "event_id"
        ]

        # Paginating backwards from `pos` should give us the event before it...
        channel = self.make_request(
            "GET",
            f"/rooms/{self.room_id}/messages?dir=b&limit=1"
            f"&from={urllib.parse.quote(pos)}",
            access_token=self.user_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            [event["event_id"] for event in channel.json_body["chunk"]],
            [before_event_id],
        )

        # ... and paginating forwards should give us the event after it.
        channel = self.make_request(
            "GET",
            f"/rooms/{self.room_id}/messages?dir=f&from={urllib.parse.quote(pos)}",
            access_token=self.user_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            [event["event_id"] for event in channel.json_body["chunk"]],
            [after_event_id],
        )

    def test_relations_from_pos(self) -> None:
        """
        Test that a `pos` can be used as the `from` token in `/relations`.
        """
        parent_id = self.helper.send(self.room_id, "parent", tok=self.user_tok)[
            "event_id"
        ]

        def send_reaction(key: str) -> str:
            return self.helper.send_event(
                self.room_id,
                EventTypes.Reaction,
                {
                    "m.relates_to": {
                        "rel_type": RelationTypes.ANNOTATION,
                        "event_id": parent_id,
                        "key": key,
                    }
                },
                tok=self.user_tok,
            )["event_id"]

        before_event_id = send_reaction("👍")
        pos = self._get_pos()
        after_event_id = send_reaction("👎")

        # Paginating backwards from `pos` should give us the relation before it...
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v1/rooms/{self.room_id}/relations/{parent_id}"
            f"?dir=b&from={urllib.parse.quote(pos)}",
            access_token=self.user_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            [event["event_id"] for event in channel.json_body["chunk"]],
            [before_event_id],
        )

        # ... and paginating forwards should give us the relation after it.
        channel = self.make_request(
            "GET",
            f"/_matrix/client/v1/rooms/{self.room_id}/relations/{parent_id}"
            f"?dir=f&from={urllib.parse.quote(pos)}",
            access_token=self.user_tok,
        )
        self.assertEqual(channel.code, 200, channel.json_body)
        self.assertEqual(
            [event["event_id"] for event in channel.json_body["chunk"]],
            [after_event_id],
        )
