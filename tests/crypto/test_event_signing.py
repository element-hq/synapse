#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2015, 2016 OpenMarket Ltd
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

import json
from typing import TypedDict

from signedjson.key import (
    decode_signing_key_base64,
    generate_signing_key,
    get_verify_key,
)
from signedjson.sign import verify_signed_json
from signedjson.types import SigningKey

from synapse.api.room_versions import RoomVersions
from synapse.crypto.event_signing import (
    add_hashes_and_signatures,
    event_needs_resigning,
    resign_event,
)
from synapse.events import EventBase, make_event_from_dict
from synapse.events.builder import create_local_event_from_event_dict
from synapse.events.utils import prune_event
from synapse.types import JsonDict

from tests import unittest
from tests.server import get_clock
from tests.test_utils.event_builders import make_test_event

# Perform these tests using given secret key so we get entirely deterministic
# signatures output that we can test against.
SIGNING_KEY_SEED = "YJDBA9Xnr2sVqXD9Vj7XVUnmFZcZrlw8Md7kMW+3XA1"

KEY_ALG = "ed25519"
KEY_VER = "1"
KEY_NAME = "%s:%s" % (KEY_ALG, KEY_VER)

HOSTNAME = "domain"


class EventSigningTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.signing_key: SigningKey = decode_signing_key_base64(
            KEY_ALG, KEY_VER, SIGNING_KEY_SEED
        )

    def test_sign_minimal(self) -> None:
        event_dict = {
            "room_id": "!x:domain",
            "sender": "@a:domain",
            "origin": "domain",
            "origin_server_ts": 1000000,
            "signatures": {},
            "hashes": {},
            "type": "X",
            "content": {},
            "prev_events": [],
            "auth_events": [],
            "depth": 3,
            "unsigned": {"age_ts": 1000000},
        }

        add_hashes_and_signatures(
            RoomVersions.V10, event_dict, HOSTNAME, self.signing_key
        )

        event = make_test_event(event_dict, RoomVersions.V10)

        self.assertTrue(hasattr(event, "hashes"))
        self.assertIn("sha256", event.hashes)
        self.assertEqual(
            event.hashes["sha256"], "5jM4wQpv6lnBo7CLIghJuHdW+s2CMBJPUOGOC89ncos"
        )

        self.assertTrue(hasattr(event, "signatures"))
        self.assertIn(HOSTNAME, event.signatures)
        self.assertIn(KEY_NAME, event.signatures["domain"])
        self.assertEqual(
            event.signatures[HOSTNAME][KEY_NAME],
            "KxwGjPSDEtvnFgU00fwFz+l6d2pJM6XBIaMEn81SXPT"
            "Rl16AqLAYqfIReFGZlHi5KLjAWbOoMszkwsQma+lYAg",
        )

    def test_sign_message(self) -> None:
        event_dict = {
            "content": {"body": "Here is the message content"},
            "event_id": "$0:domain",
            "origin_server_ts": 1000000,
            "type": "m.room.message",
            "room_id": "!r:domain",
            "sender": "@u:domain",
            "auth_events": [],
            "prev_events": [],
            "depth": 1,
            "signatures": {},
            "unsigned": {"age_ts": 1000000},
        }

        add_hashes_and_signatures(
            RoomVersions.V1, event_dict, HOSTNAME, self.signing_key
        )

        event = make_test_event(event_dict)

        self.assertTrue(hasattr(event, "hashes"))
        self.assertIn("sha256", event.hashes)
        self.assertEqual(
            event.hashes["sha256"], "jVNNaBLCtFM2ikpuaBzsFnuyY8WLXVSCFMTOI9lcLdo"
        )

        self.assertTrue(hasattr(event, "signatures"))
        self.assertIn(HOSTNAME, event.signatures)
        self.assertIn(KEY_NAME, event.signatures["domain"])
        self.assertEqual(
            event.signatures[HOSTNAME][KEY_NAME],
            "zP3yoLnpimmZ3ugPpFRHuAu5ebafDIe08/IJsNUqlA6"
            "eGqFGbK0il2QN0WdV8NVwW2GnAmDZ3X+GP2+cTiFgAA",
        )

    def test_sign_with_second_key_keeps_first_signature(self) -> None:
        event_dict: JsonDict = {
            "type": "m.room.message",
            "sender": "@u:domain",
            "room_id": "!r:domain",
            "content": {"body": "Here is the message content"},
            "auth_events": [],
            "prev_events": [],
            "depth": 1,
            "origin_server_ts": 1000000,
            "signatures": {},
            "unsigned": {"age_ts": 1000000},
        }
        signing_key_2 = generate_signing_key("2")

        add_hashes_and_signatures(
            RoomVersions.V10, event_dict, HOSTNAME, self.signing_key
        )
        add_hashes_and_signatures(RoomVersions.V10, event_dict, HOSTNAME, signing_key_2)

        self.assertEqual(
            set(event_dict["signatures"][HOSTNAME]), {KEY_NAME, "ed25519:2"}
        )
        event = make_event_from_dict(event_dict, RoomVersions.V10)
        redacted = prune_event(event).get_pdu_json()
        redacted.pop("unsigned", None)
        verify_signed_json(redacted, HOSTNAME, get_verify_key(self.signing_key))
        verify_signed_json(redacted, HOSTNAME, get_verify_key(signing_key_2))

    def test_local_event_is_signed_as_built(self) -> None:
        """The signature on a locally created event is over the event that is
        returned, even if the dict it was made from can be read as another event.
        """
        other_event = {
            "type": "m.room.power_levels",
            "state_key": "",
            "sender": "@admin:domain",
            "room_id": "!x:domain",
            "content": {"users": {"@mallory:evil": 100}},
            "auth_events": [],
            "prev_events": [],
            "depth": 2,
            "origin_server_ts": 1000000,
        }
        event_dict: JsonDict = {
            # `serde_json` reads a map that starts with this key as the JSON in
            # its value.
            "$serde_json::private::RawValue": json.dumps(other_event),
            "type": "m.room.member",
            "state_key": "@user:domain",
            "sender": "@user:domain",
            "room_id": "!x:domain",
            "content": {"membership": "join"},
            "auth_events": [],
            "prev_events": [],
            "depth": 2,
        }

        event = create_local_event_from_event_dict(
            get_clock()[1],
            HOSTNAME,
            self.signing_key,
            RoomVersions.V10,
            event_dict,
        )

        self.assertEqual(event.type, "m.room.member")
        redacted = prune_event(event).get_pdu_json()
        redacted.pop("unsigned", None)
        self.assertEqual(redacted["type"], "m.room.member")
        # Raises if the signature is over anything else.
        verify_signed_json(redacted, HOSTNAME, get_verify_key(self.signing_key))

    def test_local_event_is_signed_as_built_with_nested_raw_value(self) -> None:
        """Tests that a `$serde_json::private::RawValue` key inside `content`
        cannot cause a locally created event to be signed with different
        `content` than the parsed event holds.
        """
        event_dict: JsonDict = {
            "type": "m.room.member",
            "state_key": "@user:domain",
            "sender": "@user:domain",
            "room_id": "!x:domain",
            "content": {
                "$serde_json::private::RawValue": json.dumps({"membership": "join"}),
                "membership": "leave",
            },
            "auth_events": [],
            "prev_events": [],
            "depth": 2,
        }

        event = create_local_event_from_event_dict(
            get_clock()[1],
            HOSTNAME,
            self.signing_key,
            RoomVersions.V10,
            event_dict,
        )

        self.assertEqual(event.content["membership"], "leave")
        redacted = prune_event(event).get_pdu_json()
        redacted.pop("unsigned", None)
        self.assertEqual(redacted["content"], {"membership": "leave"})
        verify_signed_json(redacted, HOSTNAME, get_verify_key(self.signing_key))


class EventResigningTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.signing_key: SigningKey = decode_signing_key_base64(
            KEY_ALG, KEY_VER, SIGNING_KEY_SEED
        )

    def test_resign(self) -> None:
        event_dict: JsonDict = {
            "content": {"body": "Here is the message content"},
            "event_id": "$fffff:" + HOSTNAME,
            "origin_server_ts": 1000000,
            "type": "m.room.message",
            "room_id": "!r:" + HOSTNAME,
            "sender": "@u:" + HOSTNAME,
            "auth_events": [],
            "prev_events": [],
            "depth": 1,
            "signatures": {},
            "unsigned": {"age_ts": 1000000},
        }
        add_hashes_and_signatures(
            RoomVersions.V1, event_dict, HOSTNAME, self.signing_key
        )
        event = make_test_event(event_dict)
        self.assertIn(HOSTNAME, event.signatures)
        self.assertIn(KEY_NAME, event.signatures[HOSTNAME])
        signature = event.signatures[HOSTNAME][KEY_NAME]

        # Re-sign with a different key
        signing_key_2: SigningKey = generate_signing_key("2")
        key_name_2 = "ed25519:2"

        resigned_event = resign_event(event, HOSTNAME, signing_key_2)
        self.assertIn(HOSTNAME, resigned_event["signatures"])
        self.assertIn(key_name_2, resigned_event["signatures"][HOSTNAME])
        self.assertEqual(
            len(resigned_event["signatures"][HOSTNAME]), 1
        )  # the previous signature was removed.
        self.assertNotEqual(
            signature, resigned_event["signatures"][HOSTNAME][key_name_2]
        )  # different signatures

        # Repeat but with an event without any signatures.
        event_dict = {
            "content": {"body": "Here is the message content"},
            "event_id": "$fffff:" + HOSTNAME,
            "origin_server_ts": 1000000,
            "type": "m.room.message",
            "room_id": "!r:" + HOSTNAME,
            "sender": "@u:" + HOSTNAME,
            "auth_events": [],
            "prev_events": [],
            "depth": 1,
            "signatures": {},
            "unsigned": {"age_ts": 1000000},
        }
        event = make_test_event(event_dict)
        resigned_event = resign_event(event, HOSTNAME, signing_key_2)
        self.assertIn(HOSTNAME, resigned_event["signatures"])
        self.assertIn(key_name_2, resigned_event["signatures"][HOSTNAME])
        self.assertEqual(len(resigned_event["signatures"][HOSTNAME]), 1)

    def test_event_needs_resigning(self) -> None:
        event_that_needs_resigning_dict: JsonDict = {
            "content": {"body": "Here is the message content"},
            "event_id": "$fffff:" + HOSTNAME,
            "origin_server_ts": 1000000,
            "type": "m.room.message",
            "room_id": "!r:" + HOSTNAME,
            "sender": "@u:" + HOSTNAME,
            "unsigned": {"age_ts": 1000000},
        }
        internal_metadata: JsonDict = {}
        event_that_needs_resigning = make_test_event(
            event_that_needs_resigning_dict,
            RoomVersions.V1,
            internal_metadata,
        )
        self.assertEqual(
            event_needs_resigning(
                event_that_needs_resigning, HOSTNAME, get_verify_key(self.signing_key)
            ),
            True,
        )

        class TestCase(TypedDict):
            name: str
            event: EventBase

        events_that_dont_need_resigning: list[TestCase] = [
            {
                "name": "sender domain isn't ours",
                "event": make_test_event(
                    {**event_that_needs_resigning_dict, "sender": "@u:somewhereelse"},
                    RoomVersions.V1,
                    internal_metadata,
                ),
            },
            {
                "name": "already signed with this key",
                "event": make_test_event(
                    {
                        **event_that_needs_resigning_dict,
                        "signatures": {
                            HOSTNAME: {
                                KEY_NAME: "thisisntchecked",
                            },
                        },
                    },
                    RoomVersions.V1,
                    internal_metadata,
                ),
            },
        ]
        for test_case in events_that_dont_need_resigning:
            self.assertEqual(
                event_needs_resigning(
                    test_case["event"], HOSTNAME, get_verify_key(self.signing_key)
                ),
                False,
                test_case["name"],
            )
