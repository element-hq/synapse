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

"""The fermion arbiter: a sequencer for the MLS commits of rooms whose
members name this server as their arbiter.

Such a room's events and MLS group live on its members' devices, not in a
room DAG on any homeserver. Concurrent commits fork the group, and members
need to agree which branch wins. Before sending a commit, a member reports
it to the arbiter as `{"base", "epoch"}`: the name of the epoch the commit
is built on and of the one it starts, each the unpadded base64 SHA-256 of
the commit that started it. The arbiter answers with a *ruling*:

    {"room_id", "index", "canonical", "base", "ts", "prev", "signatures"}

signed with this server's federation signing key. `index` counts the room's
rulings from zero, `canonical` is the reported `epoch`, and `prev` (absent
from the first) is the hash of the previous ruling, so that a member can
tell an arbiter that issues two histories. The commit carries its ruling to
the other members, who resolve a fork in favour of the branch with the
lowest index.

The arbiter is not in the MLS group, sees only names and judges nothing: it
says what it heard of first. Every report gets a ruling, whoever it is from
and whatever it names, because a ruling grants nothing: members validate
every commit themselves and ignore rulings on commits they reject. A commit
reported again gets the ruling it already has.

A room may instead use the arbiter as a log (a "vanilla MLS" room, which
does not tolerate forks). A report then has `"vanilla_mls": true` and
carries the commit itself as `commit`: base64 of an MLS message encrypted to
the group, opaque to the server and named by its hash. It is only accepted
if it is built on a commit the log still holds (or on the room ID, which
stands for the start of the log); otherwise the answer is `{"tip": <the
latest ruling's canonical>}` and no ruling. Members read the log in order
by index, apply the commits that apply and skip the rest.

Members only talk to their own homeserver, which answers if it is the
arbiter named in the request and otherwise relays over federation (see
`synapse.rest.client.fermion` and
`synapse.federation.transport.server.fermion`).

The arbiter's state is cached here and each ruling is issued under a
per-room lock in this process, so this handler must only run on the main
process.
"""

import hashlib
import logging
from typing import TYPE_CHECKING

import attr
from canonicaljson import encode_canonical_json
from signedjson.sign import sign_json
from unpaddedbase64 import decode_base64, encode_base64

from synapse.api.errors import Codes, SynapseError
from synapse.http.servlet import assert_params_in_dict
from synapse.storage.databases.main.fermion_arbiter import FermionArbiterCommit
from synapse.types import JsonDict, RoomID
from synapse.util.async_helpers import Linearizer
from synapse.util.caches.lrucache import LruCache
from synapse.util.json import json_decoder, json_encoder

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

# How many rooms' state is cached. A miss costs one read of a single row.
ROOM_CACHE_SIZE = 10_000
# How many of a room's latest rulings are remembered, so that a commit
# reported again (a client's retry) gets the ruling it already has instead of
# a second one. A retry follows its first attempt within seconds, so this
# only needs to exceed the number of commits a busy room makes in that time.
RULINGS_KEPT = 64
# How many of the latest rulings are served to a member that asks without a
# position. A member asks so as to find out whether it is behind before it
# builds a commit, for which the latest few are enough.
LATEST_RULINGS_SERVED = 8
# How many log entries are served per request to a member reading the log.
# With `MAX_COMMIT_BYTES`, this caps a response at about 22 MiB of base64.
LOG_PAGE_SIZE = 64
# How long a room's log entries are kept. A member that has been offline for
# longer cannot catch up from the log and must be added to the group anew, so
# this is a trade between storage and how long a device may be away.
LOG_RETENTION_MS = 7 * 24 * 60 * 60 * 1000
# The largest commit accepted into a log, before base64. An MLS commit grows
# with the size of the group and the number of proposals it covers; this
# allows for groups of a few thousand members.
MAX_COMMIT_BYTES = 256 * 1024
# The longest statement witnessed. The statements that clients have witnessed
# (a hash and a key under a fixed label) are under 200 characters.
MAX_WITNESS_STATEMENT_LENGTH = 512
# The longest `base` or `epoch` accepted. Either is a hash or, for the base
# of a log's first commit, a room ID, whose maximum length this is.
MAX_NAME_LENGTH = 255


def check_room_id(room_id: str) -> None:
    """Check a room ID taken from a request path.

    The arbiter never looks the room up, but the ID is spliced into the path
    of an outbound federation request and stored, so it must be well formed.

    Raises:
        SynapseError: (400) if `room_id` is not a valid room ID, is longer
            than `MAX_NAME_LENGTH`, or contains a NUL, which PostgreSQL
            cannot store in `TEXT`.
    """
    if (
        not RoomID.is_valid(room_id)
        or len(room_id) > MAX_NAME_LENGTH
        or "\0" in room_id
    ):
        raise SynapseError(400, "Invalid room ID", Codes.INVALID_PARAM)


def ruling_name(ruling: JsonDict) -> str:
    """The hash that names a ruling in its successor's `prev`.

    Returns:
        The unpadded base64 of the SHA-256 of the ruling's canonical JSON,
        signatures included.
    """
    return encode_base64(hashlib.sha256(encode_canonical_json(ruling)).digest())


def _parse_commit(body: JsonDict, epoch: str) -> str:
    """Validate the commit carried by a report to a log.

    Args:
        body: The report.
        epoch: The report's `epoch`, which must be the commit's hash, so
            that a log entry is named by what it holds.

    Returns:
        The commit, as unpadded base64.

    Raises:
        SynapseError: (400) if `commit` is missing, is not base64 or does not
            hash to `epoch`; (413) if it is longer than `MAX_COMMIT_BYTES`.
    """
    commit = body.get("commit")
    try:
        if not isinstance(commit, str):
            raise ValueError("not a string")
        blob = decode_base64(commit)
    except ValueError:
        raise SynapseError(400, "'commit' must be a base64 string", Codes.INVALID_PARAM)
    if len(blob) > MAX_COMMIT_BYTES:
        raise SynapseError(413, "'commit' is too large", Codes.TOO_LARGE)
    if encode_base64(hashlib.sha256(blob).digest()) != epoch:
        raise SynapseError(
            400, "'epoch' is not the hash of 'commit'", Codes.INVALID_PARAM
        )
    return encode_base64(blob)


@attr.s(slots=True, frozen=True, auto_attribs=True)
class ArbiterRoomState:
    """What the arbiter remembers of a room. Stored as JSON in
    `fermion_arbiter_rooms`."""

    # The latest `RULINGS_KEPT` rulings, oldest first, keyed by `canonical`.
    rulings: dict[str, JsonDict] = attr.Factory(dict)
    # The number of rulings issued, which is the next ruling's index.
    index: int = 0

    @property
    def latest_ruling(self) -> JsonDict | None:
        """The ruling issued last, if any has been."""
        return next(reversed(self.rulings.values()), None)

    def to_json(self) -> str:
        return json_encoder.encode({"rulings": self.rulings, "index": self.index})

    @staticmethod
    def from_json(state_json: str) -> "ArbiterRoomState":
        state = json_decoder.decode(state_json)
        return ArbiterRoomState(rulings=state["rulings"], index=state["index"])


class FermionArbiterHandler:
    def __init__(self, hs: "HomeServer"):
        self._clock = hs.get_clock()
        self._server_name = hs.hostname
        self._signing_key = hs.signing_key
        self._store = hs.get_datastores().main
        # room ID -> state. Only written under the room's lock, with state
        # that has been read from or written to the database under it, so
        # that an entry is never older than the database.
        self._rooms: LruCache[str, ArbiterRoomState] = LruCache(
            max_size=ROOM_CACHE_SIZE,
            clock=self._clock,
            server_name=self._server_name,
            cache_name="fermion_arbiter_rooms",
        )
        # Serialises the issuing of a room's rulings, each of which is a
        # read-modify-write of the room's state.
        self._linearizer = Linearizer(name="fermion_arbiter", clock=self._clock)

    async def _get_state(self, room_id: str) -> ArbiterRoomState:
        """The room's state: from the cache, else the database, else new.

        This does not populate the cache: a caller that does not hold the
        room's lock may be handed state that a concurrent ruling has just
        superseded.
        """
        state = self._rooms.get(room_id)
        if state is None:
            state_json = await self._store.get_fermion_arbiter_state(room_id)
            if state_json is None:
                return ArbiterRoomState()
            state = ArbiterRoomState.from_json(state_json)
        return state

    async def submit(self, room_id: str, body: JsonDict, origin: str) -> JsonDict:
        """Rule on a commit that a member reports.

        Args:
            room_id: The room the commit is in, which must be a valid room ID.
            body: The report: `base` and `epoch`, and for a room that uses
                the arbiter as a log, `vanilla_mls` and `commit`. Other
                members are ignored.
            origin: The server the report came from, for logging.

        Returns:
            `{"ruling": <signed ruling>}`, or `{"tip": <name or None>}` if
            the commit was refused because the room's log does not hold its
            base.

        Raises:
            SynapseError: (400, 413) if the report is malformed.
        """
        assert_params_in_dict(body, ("base", "epoch"))
        base, epoch = body["base"], body["epoch"]
        for name in (base, epoch):
            if (
                not isinstance(name, str)
                or len(name) > MAX_NAME_LENGTH
                # PostgreSQL cannot store a NUL in `TEXT`.
                or "\0" in name
            ):
                raise SynapseError(
                    400,
                    f"'base' and 'epoch' must be strings of at most {MAX_NAME_LENGTH} characters, without NULs",
                    Codes.INVALID_PARAM,
                )
        is_log = bool(body.get("vanilla_mls"))
        blob = _parse_commit(body, epoch) if is_log else None

        async with self._linearizer.queue(room_id):
            state = await self._get_state(room_id)
            self._rooms.set(room_id, state)
            ruling = state.rulings.get(epoch)
            if ruling is not None:
                return {"ruling": ruling}

            # Which entry a commit is built on is the members' business:
            # they skip one that does not apply, so one built on a skipped
            # entry wastes an index and never forks the room.
            if (
                is_log
                and base != room_id
                and not await self._store.is_fermion_arbiter_commit_logged(
                    room_id, base
                )
            ):
                latest = state.latest_ruling
                tip = latest["canonical"] if latest else None
                logger.info(
                    "Refusing commit %s on %s in %s from %s: base not in log (tip %s)",
                    epoch,
                    base,
                    room_id,
                    origin,
                    tip,
                )
                return {"tip": tip}

            now_ms = self._clock.time_msec()
            ruling = {
                "room_id": room_id,
                "index": state.index,
                "canonical": epoch,
                "base": base,
                "ts": now_ms,
            }
            if state.latest_ruling is not None:
                ruling["prev"] = ruling_name(state.latest_ruling)
            ruling = sign_json(ruling, self._server_name, self._signing_key)

            rulings = {**state.rulings, epoch: ruling}
            for old in list(rulings)[:-RULINGS_KEPT]:
                del rulings[old]
            new_state = ArbiterRoomState(rulings=rulings, index=state.index + 1)
            await self._store.add_fermion_arbiter_ruling(
                room_id,
                new_state.to_json(),
                FermionArbiterCommit(
                    index=ruling["index"],
                    name=epoch,
                    ruling_json=json_encoder.encode(ruling),
                    blob=blob,
                )
                if blob is not None
                else None,
                now_ms=now_ms,
                prune_before_ms=now_ms - LOG_RETENTION_MS,
            )
            self._rooms.set(room_id, new_state)

        logger.debug(
            "Ruling %d on commit %s on %s in %s from %s",
            ruling["index"],
            epoch,
            base,
            room_id,
            origin,
        )
        return {"ruling": ruling}

    async def witness(self, user_id: str, statement: str) -> JsonDict:
        """Sign that a session of a user's, logged in now, made a statement.

        A user's devices share one MLS leaf, which any of them may move to a
        new key. A device that has been logged out keeps the leaf's key and
        could make the same move; what it cannot get is this server's word
        that it was logged in when it did. Members order two competing moves
        by the `index` of their witnesses, which counts those issued for the
        user: the later one is by a session that was logged in later.

        The server does not interpret the statement.

        Args:
            user_id: The authenticated user making the statement.
            statement: The statement, of at most
                `MAX_WITNESS_STATEMENT_LENGTH` characters.

        Returns:
            `{"user_id", "statement", "index", "ts", "signatures"}`, signed
            with this server's signing key.
        """
        # The count is kept with the arbiter's room state, under the user ID,
        # which cannot collide with a room ID as their sigils differ.
        async with self._linearizer.queue(user_id):
            state = await self._get_state(user_id)
            witness = sign_json(
                {
                    "user_id": user_id,
                    "statement": statement,
                    "index": state.index,
                    "ts": self._clock.time_msec(),
                },
                self._server_name,
                self._signing_key,
            )
            new_state = ArbiterRoomState(rulings={}, index=state.index + 1)
            await self._store.set_fermion_arbiter_state(user_id, new_state.to_json())
            self._rooms.set(user_id, new_state)
        return witness

    async def get_rulings(self, room_id: str, since: int | None) -> JsonDict:
        """Serve a room's rulings to a member.

        Args:
            room_id: The room, which must be a valid room ID.
            since: If None, the latest `LATEST_RULINGS_SERVED` rulings are
                served. Otherwise the next `LOG_PAGE_SIZE` entries of the
                room's log with an index greater than this.

        Returns:
            `{"rulings": [...], "commits": {...}}`: the rulings in ascending
            order of index, and the commits the log holds for them, in
            unpadded base64, keyed by the `canonical` of each one's ruling.
            `commits` is absent if the arbiter has issued no rulings.

        Raises:
            SynapseError: (400) if `since` does not fit in the 64 bits of
                the column it is compared with.
        """
        if since is not None and not -(2**63) <= since < 2**63:
            raise SynapseError(400, "'since' is out of range", Codes.INVALID_PARAM)
        if since is None:
            state = await self._get_state(room_id)
            rulings = list(state.rulings.values())[-LATEST_RULINGS_SERVED:]
            if not rulings:
                return {"rulings": []}
            logged = await self._store.get_fermion_arbiter_commits(
                room_id, [ruling["index"] for ruling in rulings]
            )
        else:
            logged = await self._store.get_fermion_arbiter_commits_after(
                room_id, since, LOG_PAGE_SIZE
            )
            rulings = [json_decoder.decode(commit.ruling_json) for commit in logged]
        return {
            "rulings": rulings,
            "commits": {commit.name: commit.blob for commit in logged},
        }
