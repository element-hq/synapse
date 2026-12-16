#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2014-2016 OpenMarket Ltd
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

import logging
import math
from typing import (
    TYPE_CHECKING,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    cast,
)

import attr
from prometheus_client import Counter

from synapse.api.constants import EventTypes
from synapse.events import EventBase
from synapse.events.snapshot import (
    UnpersistedEventContext,
    UnpersistedEventContextBase,
)
from synapse.logging.opentracing import tag_args, trace
from synapse.metrics import SERVER_NAME_LABEL
from synapse.storage._base import SQLBaseStore
from synapse.storage.database import (
    DatabasePool,
    LoggingDatabaseConnection,
    LoggingTransaction,
)
from synapse.storage.databases.state.bg_updates import StateBackgroundUpdateStore
from synapse.storage.engines import PostgresEngine
from synapse.storage.types import Cursor
from synapse.storage.util.sequence import build_sequence_generator
from synapse.types import MutableStateMap, StateKey, StateMap, StateMapDelta
from synapse.types.state import StateFilter
from synapse.util.caches.descriptors import cached
from synapse.util.caches.dictionary_cache import DictionaryCache
from synapse.util.cancellation import cancellable

if TYPE_CHECKING:
    from synapse.server import HomeServer
    from synapse.storage.databases.state.deletion import StateDeletionDataStore

logger = logging.getLogger(__name__)


MAX_STATE_DELTA_HOPS = 100

# The size of each level of a room's skip chain, lowest first. See
# `_skip_target`.
#
# Note that we have chosen the levels to be (32,32,32), giving a maximum number
# of state groups in a given chain to be 32,768. It also means that a given
# state change is duplicated at most 3 times (one on each level). The maximum
# depth for a reader is 93 (31+31+31, position 32,767). This is a decent balance
# between allowing long chains vs not duplicating a given change too often.
SKIP_CHAIN_LEVELS = (32, 32, 32)

# Ensure that the longer possible chain using skip chain levels does not exceed
# the max state delta hops.
assert sum(level - 1 for level in SKIP_CHAIN_LEVELS) < MAX_STATE_DELTA_HOPS


state_group_full_copies_counter = Counter(
    "synapse_state_group_full_copies",
    "Number of state groups written as a full copy of the room state, by reason: "
    "hop_limit, no_prev_group or purge",
    labelnames=["reason", SERVER_NAME_LABEL],
)


@attr.s(slots=True, frozen=True, auto_attribs=True)
class _NewStateGroup:
    """A state group to insert: its rows apply on top of `prev_group`, or are the
    full state if `prev_group` is None. `same_state_as` is only set for a skip group,
    see `_choose_delta_base_txn`."""

    state_group: int
    event_id: str
    prev_group: int | None
    # A `None` event ID is a tombstone: the key is absent from this group's
    # state. Only a group with a `prev_group` has tombstones.
    rows: StateMap[str | None]
    chain_pos: int | None = None
    same_state_as: int | None = None


@attr.s(slots=True, frozen=True, auto_attribs=True)
class _DeltaBase:
    """Where to store a new state group as a delta. Its rows apply on top of
    `group`, and it takes position `chain_pos` on the skip chain."""

    group: int
    chain_pos: int


def _skip_target(chain_pos: int) -> int:
    """Return the position that a state group at `chain_pos` is stored against.

    With `SKIP_CHAIN_LEVELS` = (32, 32, 32):

    - A position that is not a multiple of 32 targets the position before.
    - A multiple of 32, but not of 1024, targets the previous multiple of 32.
    - A multiple of 1024 targets the previous multiple of 1024.

    Skip groups hold the multiples of 32. From any position, following the
    targets reaches position 0 in at most 31 steps per level.

    `chain_pos` must be positive and less than the product of
    `SKIP_CHAIN_LEVELS`.
    """
    place = 1
    for size in SKIP_CHAIN_LEVELS:
        if chain_pos % (place * size):
            break
        place *= size
    return chain_pos - place


@attr.s(slots=True, frozen=True, auto_attribs=True)
class _GetStateGroupDelta:
    """Return type of get_state_group_delta that implements __len__, which lets
    us use the iterable flag when caching
    """

    prev_group: int | None
    delta_ids: StateMap[str] | None

    def __len__(self) -> int:
        return len(self.delta_ids) if self.delta_ids else 0


class StateGroupDataStore(StateBackgroundUpdateStore, SQLBaseStore):
    """A data store for fetching/storing state groups."""

    def __init__(
        self,
        database: DatabasePool,
        db_conn: LoggingDatabaseConnection,
        hs: "HomeServer",
        state_deletion_store: "StateDeletionDataStore",
    ):
        super().__init__(database, db_conn, hs)
        self._state_deletion_store = state_deletion_store
        self.server_name = hs.hostname

        # Export the series from the start, so that rates work from zero.
        for reason in ("hop_limit", "no_prev_group", "purge"):
            state_group_full_copies_counter.labels(
                reason=reason, **{SERVER_NAME_LABEL: self.server_name}
            )

        # Originally the state store used a single DictionaryCache to cache the
        # event IDs for the state types in a given state group to avoid hammering
        # on the state_group* tables.
        #
        # The point of using a DictionaryCache is that it can cache a subset
        # of the state events for a given state group (i.e. a subset of the keys for a
        # given dict which is an entry in the cache for a given state group ID).
        #
        # However, this poses problems when performing complicated queries
        # on the store - for instance: "give me all the state for this group, but
        # limit members to this subset of users", as DictionaryCache's API isn't
        # rich enough to say "please cache any of these fields, apart from this subset".
        # This is problematic when lazy loading members, which requires this behaviour,
        # as without it the cache has no choice but to speculatively load all
        # state events for the group, which negates the efficiency being sought.
        #
        # Rather than overcomplicating DictionaryCache's API, we instead split the
        # state_group_cache into two halves - one for tracking non-member events,
        # and the other for tracking member_events.  This means that lazy loading
        # queries can be made in a cache-friendly manner by querying both caches
        # separately and then merging the result.  So for the example above, you
        # would query the members cache for a specific subset of state keys
        # (which DictionaryCache will handle efficiently and fine) and the non-members
        # cache for all state (which DictionaryCache will similarly handle fine)
        # and then just merge the results together.
        #
        # We size the non-members cache to be smaller than the members cache as the
        # vast majority of state in Matrix (today) is member events.

        self._state_group_cache: DictionaryCache[int, StateKey, str] = DictionaryCache(
            name="*stateGroupCache*",
            clock=hs.get_clock(),
            server_name=self.server_name,
            # TODO: this hasn't been tuned yet
            max_entries=50000,
        )
        self._state_group_members_cache: DictionaryCache[int, StateKey, str] = (
            DictionaryCache(
                name="*stateGroupMembersCache*",
                clock=hs.get_clock(),
                server_name=self.server_name,
                max_entries=500000,
            )
        )

        def get_max_state_group_txn(txn: Cursor) -> int:
            txn.execute("SELECT COALESCE(max(id), 0) FROM state_groups")
            return txn.fetchone()[0]  # type: ignore

        self._state_group_seq_gen = build_sequence_generator(
            db_conn,
            self.database_engine,
            get_max_state_group_txn,
            "state_group_id_seq",
            table="state_groups",
            id_column="id",
        )

    @cached(max_entries=10000, iterable=True)
    async def get_state_group_delta(self, state_group: int) -> _GetStateGroupDelta:
        """Given a state group try to return a previous group and a delta between
        the old and the new.

        A group that is stored against a skip group (see
        `_choose_delta_base_txn`) returns the group it was written on top of,
        which has the same state as the skip group.

        Returns:
            _GetStateGroupDelta containing prev_group and delta_ids, where both may
            be None. Both are None if the group has no previous group, or if its
            delta holds a tombstone (a row with a NULL `event_id`).
        """

        def _get_state_group_delta_txn(txn: LoggingTransaction) -> _GetStateGroupDelta:
            # The group that a skip group has the state of can be deleted while
            # the skip group is in use, so only return it if it still exists.
            txn.execute(
                """
                SELECT e.prev_state_group, parent.id
                FROM state_group_edges AS e
                LEFT JOIN state_groups AS prev ON prev.id = e.prev_state_group
                LEFT JOIN state_groups AS parent ON parent.id = prev.same_state_as
                WHERE e.state_group = ?
                """,
                (state_group,),
            )
            row = cast(tuple[int, int | None] | None, txn.fetchone())
            if row is None or not row[0]:
                return _GetStateGroupDelta(None, None)
            prev_group = row[1] or row[0]

            delta_ids = cast(
                list[tuple[str, str, str | None]],
                self.db_pool.simple_select_list_txn(
                    txn,
                    table="state_groups_state",
                    keyvalues={"state_group": state_group},
                    retcols=("type", "state_key", "event_id"),
                ),
            )

            delta: dict[StateKey, str] = {}
            for event_type, state_key, event_id in delta_ids:
                if event_id is None:
                    # The callers can't yet handle a delta that removes keys, so
                    # we return (None, None) to indicate no delta.
                    #
                    # TODO: Return the removed keys once the callers handle them.
                    return _GetStateGroupDelta(None, None)
                delta[(event_type, state_key)] = event_id

            return _GetStateGroupDelta(prev_group, delta)

        return await self.db_pool.runInteraction(
            "get_state_group_delta", _get_state_group_delta_txn
        )

    @trace
    @tag_args
    @cancellable
    async def _get_state_groups_from_groups(
        self, groups: list[int], state_filter: StateFilter
    ) -> dict[int, StateMap[str]]:
        """Returns the state groups for a given set of groups from the
        database, filtering on types of state events.

        Args:
            groups: list of state group IDs to query
            state_filter: The state filter used to fetch state
                from the database.
        Returns:
            Dict of state group to state map.
        """
        results: dict[int, StateMap[str]] = {}

        chunks = [groups[i : i + 100] for i in range(0, len(groups), 100)]
        for chunk in chunks:
            res = await self.db_pool.runInteraction(
                "_get_state_groups_from_groups",
                self._get_state_groups_from_groups_txn,
                chunk,
                state_filter,
            )
            results.update(res)

        return results

    @trace
    @tag_args
    def _get_state_for_group_using_cache(
        self,
        cache: DictionaryCache[int, StateKey, str],
        group: int,
        state_filter: StateFilter,
    ) -> tuple[MutableStateMap[str], bool]:
        """Checks if group is in cache. See `get_state_for_groups`

        Args:
            cache: the state group cache to use
            group: The state group to lookup
            state_filter: The state filter used to fetch state from the database.

        Returns:
             2-tuple (`state_dict`, `got_all`).
                `got_all` is a bool indicating if we successfully retrieved all
                requests state from the cache, if False we need to query the DB for the
                missing state.
        """
        # If we are asked explicitly for a subset of keys, we only ask for those
        # from the cache. This ensures that the `DictionaryCache` can make
        # better decisions about what to cache and what to expire.
        dict_keys = None
        if not state_filter.has_wildcards():
            dict_keys = state_filter.concrete_types()

        cache_entry = cache.get(group, dict_keys=dict_keys)
        state_dict_ids = cache_entry.value

        if cache_entry.full or state_filter.is_full():
            # Either we have everything or want everything, either way
            # `is_all` tells us whether we've gotten everything.
            return state_filter.filter_state(state_dict_ids), cache_entry.full

        # tracks whether any of our requested types are missing from the cache
        missing_types = False

        if state_filter.has_wildcards():
            # We don't know if we fetched all the state keys for the types in
            # the filter that are wildcards, so we have to assume that we may
            # have missed some.
            missing_types = True
        else:
            # There aren't any wild cards, so `concrete_types()` returns the
            # complete list of event types we're wanting.
            for key in state_filter.concrete_types():
                if key not in state_dict_ids and key not in cache_entry.known_absent:
                    missing_types = True
                    break

        return state_filter.filter_state(state_dict_ids), not missing_types

    @trace
    @tag_args
    @cancellable
    async def _get_state_for_groups(
        self, groups: Iterable[int], state_filter: StateFilter | None = None
    ) -> dict[int, MutableStateMap[str]]:
        """Gets the state at each of a list of state groups, optionally
        filtering by type/state_key

        Args:
            groups: list of state groups for which we want
                to get the state.
            state_filter: The state filter used to fetch state
                from the database.
        Returns:
            Dict of state group to state map.
        """
        if state_filter is None:
            state_filter = StateFilter.all()

        member_filter, non_member_filter = state_filter.get_member_split()

        # Now we look them up in the member and non-member caches
        non_member_state, incomplete_groups_nm = self._get_state_for_groups_using_cache(
            groups, self._state_group_cache, state_filter=non_member_filter
        )

        member_state, incomplete_groups_m = self._get_state_for_groups_using_cache(
            groups, self._state_group_members_cache, state_filter=member_filter
        )

        state = dict(non_member_state)
        for group in groups:
            state[group].update(member_state[group])

        # Now fetch any missing groups from the database

        incomplete_groups = incomplete_groups_m | incomplete_groups_nm

        if not incomplete_groups:
            return state

        cache_sequence_nm = self._state_group_cache.sequence
        cache_sequence_m = self._state_group_members_cache.sequence

        # Help the cache hit ratio by expanding the filter a bit
        db_state_filter = state_filter.return_expanded()

        group_to_state_dict = await self._get_state_groups_from_groups(
            list(incomplete_groups), state_filter=db_state_filter
        )

        # Now lets update the caches
        self._insert_into_cache(
            group_to_state_dict,
            db_state_filter,
            cache_seq_num_members=cache_sequence_m,
            cache_seq_num_non_members=cache_sequence_nm,
        )

        # And finally update the result dict, by filtering out any extra
        # stuff we pulled out of the database.
        for group, group_state_dict in group_to_state_dict.items():
            # We just replace any existing entries, as we will have loaded
            # everything we need from the database anyway.
            state[group] = state_filter.filter_state(group_state_dict)

        return state

    @trace
    @tag_args
    def _get_state_for_groups_using_cache(
        self,
        groups: Iterable[int],
        cache: DictionaryCache[int, StateKey, str],
        state_filter: StateFilter,
    ) -> tuple[dict[int, MutableStateMap[str]], set[int]]:
        """Gets the state at each of a list of state groups, optionally
        filtering by type/state_key, querying from a specific cache.

        Args:
            groups: list of state groups for which we want to get the state.
            cache: the cache of group ids to state dicts which
                we will pass through - either the normal state cache or the
                specific members state cache.
            state_filter: The state filter used to fetch state from the
                database.

        Returns:
            Tuple of dict of state_group_id to state map of entries in the
            cache, and the state group ids either missing from the cache or
            incomplete.
        """
        results = {}
        incomplete_groups = set()
        for group in set(groups):
            state_dict_ids, got_all = self._get_state_for_group_using_cache(
                cache, group, state_filter
            )
            results[group] = state_dict_ids

            if not got_all:
                incomplete_groups.add(group)

        return results, incomplete_groups

    def _insert_into_cache(
        self,
        group_to_state_dict: dict[int, StateMap[str]],
        state_filter: StateFilter,
        cache_seq_num_members: int,
        cache_seq_num_non_members: int,
    ) -> None:
        """Inserts results from querying the database into the relevant cache.

        Args:
            group_to_state_dict: The new entries pulled from database.
                Map from state group to state dict
            state_filter: The state filter used to fetch state
                from the database.
            cache_seq_num_members: Sequence number of member cache since
                last lookup in cache
            cache_seq_num_non_members: Sequence number of member cache since
                last lookup in cache
        """

        # We need to work out which types we've fetched from the DB for the
        # member vs non-member caches. This should be as accurate as possible,
        # but can be an underestimate (e.g. when we have wild cards)

        member_filter, non_member_filter = state_filter.get_member_split()
        if member_filter.is_full():
            # We fetched all member events
            member_types = None
        else:
            # `concrete_types()` will only return a subset when there are wild
            # cards in the filter, but that's fine.
            member_types = member_filter.concrete_types()

        if non_member_filter.is_full():
            # We fetched all non member events
            non_member_types = None
        else:
            non_member_types = non_member_filter.concrete_types()

        for group, group_state_dict in group_to_state_dict.items():
            state_dict_members = {}
            state_dict_non_members = {}

            for k, v in group_state_dict.items():
                if k[0] == EventTypes.Member:
                    state_dict_members[k] = v
                else:
                    state_dict_non_members[k] = v

            self._state_group_members_cache.update(
                cache_seq_num_members,
                key=group,
                value=state_dict_members,
                fetched_keys=member_types,
            )

            self._state_group_cache.update(
                cache_seq_num_non_members,
                key=group,
                value=state_dict_non_members,
                fetched_keys=non_member_types,
            )

    def _insert_state_groups_txn(
        self, txn: LoggingTransaction, room_id: str, groups: Sequence[_NewStateGroup]
    ) -> None:
        """Insert new state groups into `state_groups`, `state_group_edges` and
        `state_groups_state`."""
        self.db_pool.simple_insert_many_txn(
            txn,
            table="state_groups",
            keys=("id", "room_id", "event_id", "chain_pos", "same_state_as"),
            values=[
                (g.state_group, room_id, g.event_id, g.chain_pos, g.same_state_as)
                for g in groups
            ],
        )
        self.db_pool.simple_insert_many_txn(
            txn,
            table="state_group_edges",
            keys=("state_group", "prev_state_group"),
            values=[
                (g.state_group, g.prev_group)
                for g in groups
                if g.prev_group is not None
            ],
        )
        self.db_pool.simple_insert_many_txn(
            txn,
            table="state_groups_state",
            keys=("state_group", "room_id", "type", "state_key", "event_id"),
            values=[
                (g.state_group, room_id, key[0], key[1], state_id)
                for g in groups
                for key, state_id in g.rows.items()
            ],
        )

    def _choose_delta_base_txn(
        self,
        txn: LoggingTransaction,
        room_id: str,
        event_id: str,
        prev_group: int,
    ) -> _DeltaBase | None:
        """Choose where to store a new state group that is a delta on top of
        `prev_group`.

        A room's state groups are stored as a tree with skip levels. Each group
        has a position on a chain that starts at 0 with a full copy, and is
        stored against the group at the `_skip_target` of its position. Most
        groups are stored against their parent. Skip groups hold the multiples
        of 32 and are stored 32 or 1024 positions back, so a read follows at
        most 31 edges per level back to position 0.

        The new group takes the position after `prev_group`'s, and is usually
        stored against `prev_group`. If that position is a multiple of 32, this
        first inserts a skip group there. A skip group has no event of its own.
        It has the same state as `prev_group`, stored as one delta against its
        target, which folds in every group in between. The new group is then
        stored against the skip group, at the position after it, so the rows of
        the new group are the caller's delta at every position.

        A skip group's `same_state_as` column holds `prev_group`. That is how
        `get_state_group_delta` finds the group that the new group was written on
        top of.

        After the last position of the chain the new group starts a new chain as
        a full copy.

        A `prev_group` with no position was written by an older Synapse, as one
        of a line of deltas.
        `_choose_delta_base_on_line_txn` folds the line into a skip group.

        A skip group takes its ID before the caller takes the new group's. The
        Postgres state query relies on IDs increasing along the edges.

        Args:
            event_id: The event the new group is for. A skip group records it too.

        Returns:
            The base to store the new group against, or None if it should be a
            full copy because its chain is full or a walk passed
            `MAX_STATE_DELTA_HOPS` groups.
        """
        prev_chain_pos = self.db_pool.simple_select_one_onecol_txn(
            txn,
            table="state_groups",
            keyvalues={"id": prev_group},
            retcol="chain_pos",
        )
        chain_len = math.prod(SKIP_CHAIN_LEVELS)

        if prev_chain_pos is None:
            # `prev_group` is not on a chain yet.
            return self._choose_delta_base_on_line_txn(
                txn, room_id, event_id, prev_group
            )

        # The new group goes at the next position on `prev_group`'s chain.
        chain_pos = prev_chain_pos + 1
        if chain_pos >= chain_len:
            # The chain is full. A position past the end was written with larger
            # levels.
            return None

        # If the position is not a multiple of 32, its target is `prev_group`'s
        # own position. The new group is then a plain delta on `prev_group`.
        target = _skip_target(chain_pos)
        if target == prev_chain_pos:
            return _DeltaBase(prev_group, chain_pos)

        # The position is a multiple of 32, so it needs a skip group. The skip
        # group has the same state as `prev_group`, but is stored against the
        # group at `target`. Find that group by walking back along the edges
        # from `prev_group` until a group's position is at or below `target`.
        # The skip group's delta folds together the rows of every group the
        # walk passed.
        #
        # For example, at position 64 the walk starts at `prev_group`, at
        # position 63, and stops at the skip group at 32. The new skip group at
        # 64 is stored against 32, with the rows of positions 63 down to 33
        # folded into one delta.
        #
        # On an intact chain the walk stops exactly at `target`. If purge or the
        # state compressor has rewritten edges, it can stop elsewhere, at a full
        # copy or below `target`. The skip group's state is still that of
        # `prev_group`. Only the length of reads changes.
        walk = self._walk_prev_groups_txn(txn, prev_group, target)
        if walk is None:
            # Something rewrote the chain's edges, such as the state compressor,
            # and the walk gave up.
            return None
        walked_groups, base, _ = walk

        # The new group goes on top of the skip group, at the position after it.
        return self._insert_skip_group_txn(
            txn, room_id, event_id, prev_group, base, walked_groups, chain_pos
        )

    def _choose_delta_base_on_line_txn(
        self,
        txn: LoggingTransaction,
        room_id: str,
        event_id: str,
        prev_group: int,
    ) -> _DeltaBase | None:
        """Choose where to store a new state group on top of `prev_group`, which
        has no position.

        `prev_group` is one of a line of deltas. The line ends at the first
        group that has a position, or at a full copy, which is the root of a new
        chain at position 0. A skip group takes the next position on that chain
        that skip groups hold, and folds the line and the chain down to that
        position's target. The new group is then as close to the root as its
        position allows, however long the line was.

        Returns:
            The base to store the new group against, or None if it should be a
            full copy because the chain is full or a walk passed
            `MAX_STATE_DELTA_HOPS` groups.
        """
        # Walk the groups with no position, down to the first group that has one
        # or has no edge.
        walk = self._walk_prev_groups_txn(txn, prev_group, None)
        if walk is None:
            # More than `MAX_STATE_DELTA_HOPS` deltas, which a long batch from an
            # older Synapse or the state compressor leaves. An older Synapse
            # writes a full copy at the same limit.
            return None
        walked_groups, base, base_chain_pos = walk
        if base == prev_group:
            # `prev_group` is a full copy, which acts as position 0 of a new
            # chain.
            return _DeltaBase(prev_group, 1)

        # The line is folded into a skip group at a multiple of 32. Which one
        # depends on what the line ends at.
        level = SKIP_CHAIN_LEVELS[0]
        if base_chain_pos is None:
            # The line ends at a full copy with no position. This is a room whose
            # state groups were all written by a Synapse without skip chains.
            # The full copy acts as position 0 of a new chain, so the skip group
            # takes position 32 and is stored against the full copy.
            chain_pos = level
        else:
            # The line ends at a group on a chain. This is a line an older
            # Synapse writes on a chain, during a rolling upgrade or after a
            # rollback.
            #
            # The skip group takes the next multiple of 32 above `base`'s
            # position, and is stored against that position's target. If the
            # target is further back than `base`, the groups from `base` down to
            # it are folded in too. For example, with `base` at 40 the skip group
            # goes at 64 and is stored against 32, and the rows of 40 down to 33
            # are folded in with the line's. With `base` at 0, the skip group goes
            # at 32 and is stored against `base` itself.
            chain_pos = (base_chain_pos // level + 1) * level
            if chain_pos >= math.prod(SKIP_CHAIN_LEVELS):
                # Past the end of the chain.
                return None

            target = _skip_target(chain_pos)
            if base_chain_pos > target:
                walk = self._walk_prev_groups_txn(txn, base, target)
                if walk is None:
                    return None
                walked_groups += walk[0]
                base = walk[1]

        # The new group goes on top of the skip group, at the position after it.
        return self._insert_skip_group_txn(
            txn, room_id, event_id, prev_group, base, walked_groups, chain_pos
        )

    def _insert_skip_group_txn(
        self,
        txn: LoggingTransaction,
        room_id: str,
        event_id: str,
        prev_group: int,
        base: int,
        walked_groups: list[int],
        chain_pos: int,
    ) -> _DeltaBase:
        """Insert a skip group at `chain_pos` with the state of `prev_group`. It
        is stored against `base`, with the rows of the `walked_groups` folded
        into one delta.

        Args:
            room_id: The room of the new group.
            event_id: The event the new group is for. The skip group has no event
                of its own, so it records this one.
            prev_group: The group that the new group is written on top of. The
                skip group has its state, and names it in `same_state_as`.
            base: The group to store the skip group against.
            walked_groups: The groups from `prev_group` down to `base`, nearest
                first, not including `base`. Their rows are folded into the skip
                group's delta.
            chain_pos: The skip group's position, a multiple of 32.

        Returns:
            The base for the new group, which is the skip group.
        """
        # Check that the skip group's base still exists, and delay its deletion
        # if one is pending, as the caller did for `prev_group`.
        if self._state_deletion_store._check_state_groups_and_bump_deletion_txn(
            txn, {base}
        ):
            raise Exception(
                f"Trying to persist state with unpersisted base group: {base!r}"
            )

        skip_group = self._state_group_seq_gen.get_next_id_txn(txn)
        rows = self._fold_rows_txn(txn, walked_groups)
        self._insert_state_groups_txn(
            txn,
            room_id,
            [_NewStateGroup(skip_group, event_id, base, rows, chain_pos, prev_group)],
        )

        # The position after a skip group's always has the skip group as its
        # target.
        return _DeltaBase(skip_group, chain_pos + 1)

    def _walk_prev_groups_txn(
        self, txn: LoggingTransaction, state_group: int, target: int | None
    ) -> tuple[list[int], int, int | None] | None:
        """Walk back along the `prev_group` edges from `state_group` until a
        group fails the test below.

        At each group the walk applies a test. If the group passes, the walk
        steps on to the group it is stored against. The test is:

        - With a `target`, the group's position is above `target`. This finds
          the group at the target position of a new skip group.
        - With no `target`, the group's position is NULL. This walks a line of
          groups with no position down to the first group that has one.

        The walk stops at the first group that fails the test. It also stops at
        a group with no edge, which is a full copy. The skip group is stored
        against the group the walk stops at, with the rows of the groups it
        passed folded in.

        Returns:
            The groups the walk passed, nearest first, then the group it stopped
            at and that group's position. None if the walk passed
            `MAX_STATE_DELTA_HOPS` groups without stopping.
        """
        if target is None:
            keep_walking = "g.chain_pos IS NULL"
            args: tuple[int, ...] = (state_group, MAX_STATE_DELTA_HOPS + 1)
        else:
            keep_walking = "g.chain_pos > ?"
            args = (state_group, target, MAX_STATE_DELTA_HOPS + 1)

        # Each recursive step tests the group it is on (`g`), and only if that
        # passes adds the group it is stored against. So the group that fails
        # the test is still returned, as the last row. A group with no edge adds
        # nothing, which ends the walk there too.
        sql = f"""
            WITH RECURSIVE walk(state_group, depth) AS (
                SELECT CAST(? AS BIGINT), 0
                UNION ALL
                SELECT e.prev_state_group, w.depth + 1
                FROM walk AS w
                INNER JOIN state_groups AS g ON g.id = w.state_group
                INNER JOIN state_group_edges AS e ON e.state_group = w.state_group
                WHERE {keep_walking} AND w.depth < ?
            )
            SELECT w.state_group, g.chain_pos
            FROM walk AS w
            INNER JOIN state_groups AS g ON g.id = w.state_group
            ORDER BY w.depth
        """
        txn.execute(sql, args)
        walk = cast(list[tuple[int, int | None]], txn.fetchall())

        # We cap the walk so that a single state write can't do an unbounded
        # amount of work, both here and when `_fold_rows_txn` reads the rows of
        # every group we walked past. Normally walks are short: at most 62
        # groups on an intact chain, and at most 100 on a line that an older
        # Synapse wrote. Longer walks only happen after a big batch from an
        # older Synapse, or when something like the state compressor has
        # rewritten the edges. Then we give up and the caller writes a full copy
        # instead, which is what Synapse has always done after 100 deltas. The
        # full copy starts a new chain, so later writes are cheap again.
        #
        # The query goes one step past the cap, so if it returns that extra row
        # the walk hadn't finished by the cap.
        if len(walk) > MAX_STATE_DELTA_HOPS + 1:
            return None

        base, base_chain_pos = walk[-1]
        return [group for group, _ in walk[:-1]], base, base_chain_pos

    def _fold_rows_txn(
        self, txn: LoggingTransaction, walked_groups: list[int]
    ) -> dict[StateKey, str | None]:
        """Fold the rows of the groups that `_walk_prev_groups_txn` walked, nearest
        first, into one delta on top of the group the walk stopped at.

        The delta keeps any tombstone (a `None` event ID) that the groups hold,
        because the group it is on top of may have that key. That only copies a
        tombstone that is already in the database. The fold never creates one.
        """
        rows_by_group: dict[int, dict[StateKey, str | None]] = {
            g: {} for g in walked_groups
        }
        for group, event_type, state_key, event_id in cast(
            list[tuple[int, str, str, str | None]],
            self.db_pool.simple_select_many_txn(
                txn,
                table="state_groups_state",
                column="state_group",
                iterable=walked_groups,
                keyvalues={},
                retcols=("state_group", "type", "state_key", "event_id"),
            ),
        ):
            rows_by_group[group][(event_type, state_key)] = event_id

        # Nearer groups win.
        folded: dict[StateKey, str | None] = {}
        for group in reversed(walked_groups):
            folded.update(rows_by_group[group])
        return folded

    @trace
    @tag_args
    async def store_state_deltas_for_batched(
        self,
        events_and_context: list[tuple[EventBase, UnpersistedEventContextBase]],
        room_id: str,
        prev_group: int,
    ) -> list[tuple[EventBase, UnpersistedEventContext]]:
        """Generate and store state deltas for a group of events and contexts created to be
        batch persisted. Note that all the events must be in a linear chain (ie a <- b <- c).

        Args:
            events_and_context: the events to generate and store a state groups for
            and their associated contexts
            room_id: the id of the room the events were created for
            prev_group: the state group of the last event persisted before the batched events
            were created
        """

        def insert_deltas_group_txn(
            txn: LoggingTransaction,
            events_and_context: list[tuple[EventBase, UnpersistedEventContext]],
            prev_group: int,
        ) -> tuple[list[tuple[EventBase, UnpersistedEventContext]], int]:
            """Generate and store state groups for the provided events and contexts.

            Requires that we have the state as a delta from the last persisted state group.

            Returns:
                The events and contexts, and the number of state groups written as
                a full copy.
            """

            # We need to check that the prev group isn't about to be deleted
            is_missing = (
                self._state_deletion_store._check_state_groups_and_bump_deletion_txn(
                    txn,
                    {prev_group},
                )
            )
            if is_missing:
                raise Exception(
                    "Trying to persist state with unpersisted prev_group: %r"
                    % (prev_group,)
                )

            num_state_groups = sum(
                1 for event, _ in events_and_context if event.is_state()
            )

            # The groups go on the skip chain by the same rules as
            # `store_state_group`. Most are a plain delta from the group before
            # them at the next position, which needs nothing from the database,
            # so they are inserted together. The first group, and a group at a
            # multiple of 32, go through `_choose_delta_base_txn`. That reads the
            # groups before it from the database, so the groups so far are
            # inserted first. It can insert a skip group, and IDs must increase
            # along the edges, so the IDs of the groups after it are taken
            # afterwards.
            new_groups: list[_NewStateGroup] = []
            state_group_iter: Iterator[int] = iter(())
            chain_pos: int | None = None
            full_copies = 0
            sg_before = prev_group
            for event, context in events_and_context:
                if not event.is_state():
                    context.state_group_after_event = sg_before
                    context.state_group_before_event = sg_before
                    continue

                delta = {(event.type, event.state_key): event.event_id}
                rows: StateMap[str] = delta
                base: _DeltaBase | None
                if chain_pos is not None and (chain_pos + 1) % SKIP_CHAIN_LEVELS[0]:
                    base = _DeltaBase(sg_before, chain_pos + 1)
                else:
                    self._insert_state_groups_txn(txn, room_id, new_groups)
                    num_state_groups -= len(new_groups)
                    new_groups = []

                    base = self._choose_delta_base_txn(
                        txn, room_id, event.event_id, sg_before
                    )
                    if base is None:
                        assert context.state_map_before_event is not None
                        rows = {**context.state_map_before_event, **delta}
                        full_copies += 1

                    state_group_iter = iter(
                        self._state_group_seq_gen.get_next_mult_txn(
                            txn, num_state_groups
                        )
                    )

                sg_after = next(state_group_iter)
                chain_pos = base.chain_pos if base is not None else 0
                new_groups.append(
                    _NewStateGroup(
                        sg_after,
                        event.event_id,
                        base.group if base is not None else None,
                        rows,
                        chain_pos,
                    )
                )
                context.state_group_after_event = sg_after
                context.state_group_before_event = sg_before
                context.state_delta_due_to_event = delta
                sg_before = sg_after

            self._insert_state_groups_txn(txn, room_id, new_groups)

            return events_and_context, full_copies

        amended_events_and_context, full_copies = await self.db_pool.runInteraction(
            "store_state_deltas_for_batched.insert_deltas_group",
            insert_deltas_group_txn,
            events_and_context,
            prev_group,
        )
        # Counted after `runInteraction` returns, as in `store_state_group`.
        if full_copies:
            state_group_full_copies_counter.labels(
                reason="hop_limit", **{SERVER_NAME_LABEL: self.server_name}
            ).inc(full_copies)
        return amended_events_and_context

    @trace
    @tag_args
    async def store_state_group(
        self,
        event_id: str,
        room_id: str,
        prev_group: int | None,
        delta_ids: StateMapDelta | None,
        current_state_ids: StateMap[str] | None,
    ) -> int:
        """Store a new set of state, returning a newly assigned state group.

        At least one of `current_state_ids` and `prev_group` must be provided. Whenever
        `prev_group` is not None, `delta_ids` must also not be None.

        Args:
            event_id: The event ID for which the state was calculated
            room_id
            prev_group: A previous state group for the room.
            delta_ids: The delta between state at `prev_group` and
                `current_state_ids`, if `prev_group` was given. A key that maps
                to `None` is absent from the new state, and is stored as a
                tombstone, a row with a NULL `event_id`.
            current_state_ids: The state to store. Map of (type, state_key)
                to event_id.

        Returns:
            The state group ID
        """

        if prev_group is None and current_state_ids is None:
            raise Exception("current_state_ids and prev_group can't both be None")

        if prev_group is not None and delta_ids is None:
            raise Exception("delta_ids is None when prev_group is not None")

        def insert_delta_group_txn(
            txn: LoggingTransaction, prev_group: int, delta_ids: StateMapDelta
        ) -> int | None:
            """Try and persist the new group as a delta.

            Requires that we have the state as a delta from a previous state group.

            Returns:
                The state group if successfully created, or None if the state
                needs to be persisted as a full state.
            """

            # We need to check that the prev group isn't about to be deleted
            is_missing = (
                self._state_deletion_store._check_state_groups_and_bump_deletion_txn(
                    txn,
                    {prev_group},
                )
            )
            if is_missing:
                raise Exception(
                    "Trying to persist state with unpersisted prev_group: %r"
                    % (prev_group,)
                )

            base = self._choose_delta_base_txn(txn, room_id, event_id, prev_group)
            if base is None:
                return None

            state_group = self._state_group_seq_gen.get_next_id_txn(txn)
            self._insert_state_groups_txn(
                txn,
                room_id,
                [
                    _NewStateGroup(
                        state_group, event_id, base.group, delta_ids, base.chain_pos
                    )
                ],
            )

            return state_group

        def insert_full_state_txn(
            txn: LoggingTransaction, current_state_ids: StateMap[str]
        ) -> int:
            """Persist the full state, returning the new state group."""
            state_group = self._state_group_seq_gen.get_next_id_txn(txn)
            self._insert_state_groups_txn(
                txn,
                room_id,
                [_NewStateGroup(state_group, event_id, None, current_state_ids, 0)],
            )

            # Prefill the state group caches with this group.
            # It's fine to use the sequence like this as the state group map
            # is immutable. (If the map wasn't immutable then this prefill could
            # race with another update)

            current_member_state_ids = {
                s: ev
                for (s, ev) in current_state_ids.items()
                if s[0] == EventTypes.Member
            }
            txn.call_after(
                self._state_group_members_cache.update,
                self._state_group_members_cache.sequence,
                key=state_group,
                value=current_member_state_ids,
            )

            current_non_member_state_ids = {
                s: ev
                for (s, ev) in current_state_ids.items()
                if s[0] != EventTypes.Member
            }
            txn.call_after(
                self._state_group_cache.update,
                self._state_group_cache.sequence,
                key=state_group,
                value=current_non_member_state_ids,
            )

            return state_group

        if prev_group is not None:
            state_group = await self.db_pool.runInteraction(
                "store_state_group.insert_delta_group",
                insert_delta_group_txn,
                prev_group,
                delta_ids,
            )
            if state_group is not None:
                return state_group

        # We're going to persist the state as a complete group rather than
        # a delta, so first we need to ensure we have loaded the state map
        # from the database.
        if current_state_ids is None:
            assert prev_group is not None
            assert delta_ids is not None
            groups = await self._get_state_for_groups([prev_group])
            new_state = dict(groups[prev_group])
            for key, state_id in delta_ids.items():
                if state_id is None:
                    new_state.pop(key, None)
                else:
                    new_state[key] = state_id
            current_state_ids = new_state

        state_group = await self.db_pool.runInteraction(
            "store_state_group.insert_full_state",
            insert_full_state_txn,
            current_state_ids,
        )
        # Counted after `runInteraction` returns. `txn.call_after` callbacks also
        # run for attempts that were retried, so they would count a retried write
        # twice. A delta is only refused at the hop limit, which includes a full
        # skip chain.
        state_group_full_copies_counter.labels(
            reason="hop_limit" if prev_group is not None else "no_prev_group",
            **{SERVER_NAME_LABEL: self.server_name},
        ).inc()
        return state_group

    async def purge_unreferenced_state_groups(
        self,
        room_id: str,
        state_groups_to_sequence_numbers: Mapping[int, int],
    ) -> bool:
        """Deletes no longer referenced state groups and de-deltas any state
        groups that reference them.

        Args:
            room_id: The room the state groups belong to (must all be in the
                same room).
            state_groups_to_delete: Set of all state groups to delete.

        Returns:
            Whether any state groups were actually deleted.
        """

        deleted, rewritten = await self.db_pool.runInteraction(
            "purge_unreferenced_state_groups",
            self._purge_unreferenced_state_groups,
            room_id,
            state_groups_to_sequence_numbers,
        )
        state_group_full_copies_counter.labels(
            reason="purge", **{SERVER_NAME_LABEL: self.server_name}
        ).inc(rewritten)
        return deleted

    def _purge_unreferenced_state_groups(
        self,
        txn: LoggingTransaction,
        room_id: str,
        state_groups_to_sequence_numbers: Mapping[int, int],
    ) -> tuple[bool, int]:
        """Returns whether any state groups were deleted, and how many remaining
        state groups were rewritten as full copies."""
        state_groups_to_delete = self._state_deletion_store.get_state_groups_ready_for_potential_deletion_txn(
            txn, state_groups_to_sequence_numbers
        )

        if not state_groups_to_delete:
            return False, 0

        logger.info(
            "[purge] found %i state groups to delete", len(state_groups_to_delete)
        )

        rows = cast(
            list[tuple[int]],
            self.db_pool.simple_select_many_txn(
                txn,
                table="state_group_edges",
                column="prev_state_group",
                iterable=state_groups_to_delete,
                keyvalues={},
                retcols=("state_group",),
            ),
        )

        remaining_state_groups = {
            state_group
            for (state_group,) in rows
            if state_group not in state_groups_to_delete
        }

        logger.info(
            "[purge] de-delta-ing %i remaining state groups",
            len(remaining_state_groups),
        )

        # Now we turn the state groups that reference to-be-deleted state
        # groups to non delta versions.
        for sg in remaining_state_groups:
            logger.info("[purge] de-delta-ing remaining state group %s", sg)
            curr_state_by_group = self._get_state_groups_from_groups_txn(txn, [sg])
            curr_state = curr_state_by_group[sg]

            self.db_pool.simple_delete_txn(
                txn, table="state_groups_state", keyvalues={"state_group": sg}
            )

            self.db_pool.simple_delete_txn(
                txn, table="state_group_edges", keyvalues={"state_group": sg}
            )

            self.db_pool.simple_insert_many_txn(
                txn,
                table="state_groups_state",
                keys=("state_group", "room_id", "type", "state_key", "event_id"),
                values=[
                    (sg, room_id, key[0], key[1], state_id)
                    for key, state_id in curr_state.items()
                ],
            )

        logger.info("[purge] removing redundant state groups")
        txn.execute_batch(
            "DELETE FROM state_groups_state WHERE state_group = ?",
            [(sg,) for sg in state_groups_to_delete],
        )
        txn.execute_batch(
            "DELETE FROM state_group_edges WHERE state_group = ?",
            [(sg,) for sg in state_groups_to_delete],
        )
        txn.execute_batch(
            "DELETE FROM state_groups WHERE id = ?",
            [(sg,) for sg in state_groups_to_delete],
        )
        txn.execute_batch(
            "DELETE FROM state_groups_pending_deletion WHERE state_group = ?",
            [(sg,) for sg in state_groups_to_delete],
        )

        return True, len(remaining_state_groups)

    @trace
    @tag_args
    async def get_previous_state_groups(
        self, state_groups: Iterable[int]
    ) -> dict[int, int]:
        """Fetch the previous groups of the given state groups.

        Args:
            state_groups

        Returns:
            A mapping from state group to previous state group.
        """

        rows = cast(
            list[tuple[int, int]],
            await self.db_pool.simple_select_many_batch(
                table="state_group_edges",
                column="state_group",
                iterable=state_groups,
                keyvalues={},
                retcols=("state_group", "prev_state_group"),
                desc="get_previous_state_groups",
            ),
        )

        return dict(rows)

    @trace
    @tag_args
    async def get_next_state_groups(
        self, state_groups: Iterable[int]
    ) -> dict[int, int]:
        """Fetch the groups that have the given state groups as their previous
        state groups.

        Args:
            state_groups

        Returns:
            A mapping from state group to previous state group.
        """

        rows = cast(
            list[tuple[int, int]],
            await self.db_pool.simple_select_many_batch(
                table="state_group_edges",
                column="prev_state_group",
                iterable=state_groups,
                keyvalues={},
                retcols=("state_group", "prev_state_group"),
                desc="get_next_state_groups",
            ),
        )

        return dict(rows)

    async def purge_room_state(self, room_id: str) -> None:
        return await self.db_pool.runInteraction(
            "purge_room_state",
            self._purge_room_state_txn,
            room_id,
        )

    def _purge_room_state_txn(
        self,
        txn: LoggingTransaction,
        room_id: str,
    ) -> None:
        # Delete all edges that reference a state group linked to room_id
        logger.info("[purge] removing %s from state_group_edges", room_id)

        if isinstance(self.database_engine, PostgresEngine):
            # Disable statement timeouts for this transaction; purging rooms can
            # take a while!
            txn.execute("SET LOCAL statement_timeout = 0")

        txn.execute(
            """
            DELETE FROM state_group_edges AS sge WHERE sge.state_group IN (
                SELECT id FROM state_groups AS sg WHERE sg.room_id = ?
            )""",
            (room_id,),
        )

        # state_groups_state table has a room_id column but no index on it, unlike state_groups,
        # so we delete them by matching the room_id through the state_groups table.
        logger.info("[purge] removing %s from state_groups_state", room_id)
        txn.execute(
            """
            DELETE FROM state_groups_state AS sgs WHERE sgs.state_group IN (
                SELECT id FROM state_groups AS sg WHERE sg.room_id = ?
            )""",
            (room_id,),
        )

        logger.info("[purge] removing %s from state_groups", room_id)
        self.db_pool.simple_delete_txn(
            txn,
            table="state_groups",
            keyvalues={"room_id": room_id},
        )
