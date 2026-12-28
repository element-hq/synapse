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
# <https://www.gnu.org/licenses/agpl_3.0.html>.
#
#


import hashlib
from typing import Any
from unittest.mock import patch

from parameterized import param, parameterized
from signedjson.key import encode_verify_key_base64, get_verify_key
from unpaddedbase64 import encode_base64

from synapse.api.constants import EventTypes, Membership
from synapse.api.room_versions import RoomVersion, RoomVersions
from synapse.crypto import keyring
from synapse.crypto.event_signing import (
    add_hashes_and_signatures,
    compute_content_hash,
)
from synapse.events import make_event_from_dict
from synapse.federation.federation_base import InvalidEventSignatureError
from synapse.types import JsonDict

from tests import unittest


class FederationBaseTestCase(unittest.HomeserverTestCase):
    def test_events_signed_by_banned_key_are_refused(self) -> None:
        """Ensure that event JSON signed using a banned server_signing_key fails verification."""
        event_dict = {
            "content": {"body": "Here is the message content"},
            "origin_server_ts": 1000000,
            "type": "m.room.message",
            "room_id": "!r:domain",
            "sender": f"@u:{self.hs.config.server.server_name}",
            "auth_events": [],
            "prev_events": [],
            "depth": 1,
            "signatures": {},
            "unsigned": {"age_ts": 1000000},
        }

        add_hashes_and_signatures(
            self.hs.config.server.default_room_version,
            event_dict,
            self.hs.config.server.server_name,
            self.hs.signing_key,
        )
        event = make_event_from_dict(
            event_dict, self.hs.config.server.default_room_version
        )
        fs = self.hs.get_federation_server()

        # Ensure the signatures check out normally
        self.get_success(
            fs._check_sigs_and_hash(self.hs.config.server.default_room_version, event)
        )

        # Patch the list of banned signing keys and ensure the signature check fails
        with patch.object(
            keyring,
            "BANNED_SERVER_SIGNING_KEYS",
            (encode_verify_key_base64(get_verify_key(self.hs.signing_key))),
        ):
            self.get_failure(
                fs._check_sigs_and_hash(
                    self.hs.config.server.default_room_version, event
                ),
                InvalidEventSignatureError,
            )


WELL_FORMED_3PID = {
    "signed": {"mxid": "@bob:evil.example", "token": "t", "signatures": {}}
}


class ThirdPartyInviteSignatureExemptionTestCase(unittest.HomeserverTestCase):
    # In all these scenarios, an invite from @alice:victim.example is only signed by evil.example,
    # so there is NO sender signature. This is normally only allowed for 3PID invites.
    @parameterized.expand(
        [
            # The attack: `third_party_invite` claims the exemption, but the content
            # hash is wrong, so it gets redacted, which converts it into a normal invite,
            # which then gets authorised WITHOUT a sender signature.
            # Why: Redaction strips a non-object `third_party_invite` in v11+...
            param(
                "v12_non_object_bad_hash",
                room_version=RoomVersions.V12,
                third_party_invite=1,
                hash_ok=False,
                accepted=False,
            ),
            # Before v11, an otherwise correct but redacted 3pid invite turns it into
            # a normal invite, thus not accepted.
            param(
                "v10_well_formed_bad_hash",
                room_version=RoomVersions.V10,
                third_party_invite=WELL_FORMED_3PID,
                hash_ok=False,
                accepted=False,
            ),
            # A plain invite always needs the sender's signature, regardless of whether the content hash is good
            param(
                "v12_plain_bad_hash",
                room_version=RoomVersions.V12,
                third_party_invite=None,
                hash_ok=False,
                accepted=False,
            ),
            param(
                "v12_plain",
                room_version=RoomVersions.V12,
                third_party_invite=None,
                hash_ok=True,
                accepted=False,
            ),
            # Genuine 3pid invites are still exempt in both room versions
            param(
                "v12_well_formed",
                room_version=RoomVersions.V12,
                third_party_invite=WELL_FORMED_3PID,
                hash_ok=True,
                accepted=True,
            ),
            param(
                "v10_well_formed",
                room_version=RoomVersions.V10,
                third_party_invite=WELL_FORMED_3PID,
                hash_ok=True,
                accepted=True,
            ),
            # ... including redacted ones in v11+, where `third_party_invite.signed`
            # survives redaction.
            param(
                "v12_well_formed_bad_hash",
                room_version=RoomVersions.V12,
                third_party_invite=WELL_FORMED_3PID,
                hash_ok=False,
                accepted=True,
            ),
        ]
    )
    def test_3pid_invite_signature_exemption(
        self,
        _name: str,
        room_version: RoomVersion,
        third_party_invite: Any,
        hash_ok: bool,
        accepted: bool,
    ) -> None:
        """An invite from @alice:victim.example, signed only by evil.example, is
        accepted only if it is exempt from the sender's signature as an invite via 3pid,
        decided on the event as it will be authorised."""
        fs = self.hs.get_federation_server()

        async def verify_event_for_server(server: str, *args: Any) -> None:
            if server != "evil.example":
                raise Exception(f"no valid signature from {server}")

        fs.keyring.verify_event_for_server = verify_event_for_server  # type: ignore[method-assign,assignment]

        content: JsonDict = {"membership": Membership.INVITE}
        if third_party_invite is not None:
            content["third_party_invite"] = third_party_invite
        event_dict: JsonDict = {
            "type": EventTypes.Member,
            "state_key": "@bob:evil.example",
            "sender": "@alice:victim.example",
            "room_id": "!room:victim.example",
            "content": content,
            "depth": 5,
            "origin_server_ts": 1000,
            "prev_events": ["$prev"],
            "auth_events": ["$auth"],
            "signatures": {"evil.example": {"ed25519:a": "AAAA"}},
        }
        if hash_ok:
            name, digest = compute_content_hash(event_dict, hashlib.sha256)
            event_dict["hashes"] = {name: encode_base64(digest)}
        else:
            event_dict["hashes"] = {"sha256": "d3Jvbmc"}
        event = make_event_from_dict(event_dict, room_version)

        d = fs._check_sigs_and_hash(room_version, event)
        if accepted:
            self.get_success(d)
        else:
            self.get_failure(d, InvalidEventSignatureError)
