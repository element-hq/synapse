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

import attr

from synapse.storage._base import SQLBaseStore
from synapse.storage.database import LoggingTransaction


@attr.s(slots=True, frozen=True, auto_attribs=True)
class FermionArbiterCommit:
    """A row of `fermion_arbiter_commits`: a logged commit and its ruling."""

    # The ruling's `index`.
    index: int
    # The ruling's `canonical`: the unpadded base64 SHA-256 of the commit.
    name: str
    # The signed ruling, as JSON.
    ruling_json: str
    # The commit, in unpadded base64.
    blob: str


class FermionArbiterStore(SQLBaseStore):
    """Storage for the experimental fermion arbiter. See
    `synapse.handlers.fermion_arbiter`, which is the only caller and writes
    from the main process only."""

    async def get_fermion_arbiter_state(self, room_id: str) -> str | None:
        """Fetch what the arbiter remembers of a room.

        Returns:
            The JSON last stored for the room by `add_fermion_arbiter_ruling`,
            or None if the arbiter has never ruled on it.
        """
        return await self.db_pool.simple_select_one_onecol(
            table="fermion_arbiter_rooms",
            keyvalues={"room_id": room_id},
            retcol="state",
            allow_none=True,
            desc="get_fermion_arbiter_state",
        )

    async def set_fermion_arbiter_state(self, key: str, state_json: str) -> None:
        """Replace the state stored under `key` in `fermion_arbiter_rooms`,
        for state that is not a room's (see `add_fermion_arbiter_ruling` for
        that)."""
        await self.db_pool.simple_upsert(
            table="fermion_arbiter_rooms",
            keyvalues={"room_id": key},
            values={"state": state_json},
            desc="set_fermion_arbiter_state",
        )

    async def add_fermion_arbiter_ruling(
        self,
        room_id: str,
        state_json: str,
        commit: FermionArbiterCommit | None,
        now_ms: int,
        prune_before_ms: int,
    ) -> None:
        """Persist a newly issued ruling.

        The room's state and its log are written in one transaction, so that
        a ruling the arbiter remembers issuing for a logged commit always has
        its row in the log.

        Args:
            room_id: The room ruled on.
            state_json: The room's state including the new ruling, which
                replaces the state stored.
            commit: The commit to append to the room's log with its ruling,
                if the room keeps one.
            now_ms: The time to record against the log entry.
            prune_before_ms: If a commit is appended, the room's log entries
                written before this time are deleted.
        """

        def add_fermion_arbiter_ruling_txn(txn: LoggingTransaction) -> None:
            self.db_pool.simple_upsert_txn(
                txn,
                table="fermion_arbiter_rooms",
                keyvalues={"room_id": room_id},
                values={"state": state_json},
            )
            if commit is None:
                return
            self.db_pool.simple_insert_txn(
                txn,
                table="fermion_arbiter_commits",
                values={
                    "room_id": room_id,
                    "idx": commit.index,
                    "name": commit.name,
                    "ruling": commit.ruling_json,
                    "blob": commit.blob,
                    "ts": now_ms,
                },
            )
            # This walks the room's whole log (via the primary key), which
            # the retention period keeps short.
            txn.execute(
                "DELETE FROM fermion_arbiter_commits WHERE room_id = ? AND ts < ?",
                (room_id, prune_before_ms),
            )

        await self.db_pool.runInteraction(
            "add_fermion_arbiter_ruling", add_fermion_arbiter_ruling_txn
        )

    async def is_fermion_arbiter_commit_logged(self, room_id: str, name: str) -> bool:
        """Whether the room's log holds a commit named `name`."""
        rows = await self.db_pool.execute(
            "is_fermion_arbiter_commit_logged",
            "SELECT 1 FROM fermion_arbiter_commits"
            " WHERE room_id = ? AND name = ? LIMIT 1",
            room_id,
            name,
        )
        return bool(rows)

    async def get_fermion_arbiter_commits(
        self, room_id: str, indexes: list[int]
    ) -> list[FermionArbiterCommit]:
        """Fetch the room's log entries with the given ruling indexes.

        Returns:
            Those that the log holds, in no particular order.
        """
        rows = await self.db_pool.simple_select_many_batch(
            table="fermion_arbiter_commits",
            column="idx",
            iterable=indexes,
            retcols=("idx", "name", "ruling", "blob"),
            keyvalues={"room_id": room_id},
            desc="get_fermion_arbiter_commits",
        )
        return [FermionArbiterCommit(*row) for row in rows]

    async def get_fermion_arbiter_commits_after(
        self, room_id: str, after_index: int, limit: int
    ) -> list[FermionArbiterCommit]:
        """Fetch a page of the room's log.

        Args:
            room_id: The room whose log to read.
            after_index: Only entries with a greater ruling index are
                returned. The caller pages by passing the greatest index it
                has seen.
            limit: The most entries to return.

        Returns:
            The entries in ascending order of index.
        """
        rows = await self.db_pool.execute(
            "get_fermion_arbiter_commits_after",
            "SELECT idx, name, ruling, blob FROM fermion_arbiter_commits"
            " WHERE room_id = ? AND idx > ? ORDER BY idx LIMIT ?",
            room_id,
            after_index,
            limit,
        )
        return [FermionArbiterCommit(*row) for row in rows]
