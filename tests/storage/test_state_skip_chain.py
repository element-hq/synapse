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

import random
from typing import Collection, cast
from unittest.mock import patch

from twisted.internet.testing import MemoryReactor

from synapse.api.room_versions import RoomVersions
from synapse.rest import admin
from synapse.rest.client import login, room
from synapse.server import HomeServer
from synapse.storage.databases.state.store import SKIP_CHAIN_LEVELS, _skip_target
from synapse.types import MutableStateMap, StateMap
from synapse.types.state import StateFilter
from synapse.util.clock import Clock

from tests.storage import test_state_tombstones
from tests.unittest import HomeserverTestCase, TestCase

# Small levels, so that a few dozen groups fold at every level and fill a chain.
LEVELS = (4, 4, 4)


def _digit_sum(chain_pos: int, levels: tuple[int, ...] = LEVELS) -> int:
    """Return the sum of the digits of `chain_pos` in the mixed radix of `levels`,
    which is the number of edges from a group at that position to position 0."""
    total = 0
    for size in levels:
        total += chain_pos % size
        chain_pos //= size
    return total


@patch("synapse.storage.databases.state.store.SKIP_CHAIN_LEVELS", LEVELS)
class StateSkipChainTestCase(HomeserverTestCase):
    """Tests for storing state groups on a skip chain."""

    servlets = [
        admin.register_servlets,
        login.register_servlets,
        room.register_servlets,
    ]

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.main_store = hs.get_datastores().main
        self.state_store = hs.get_datastores().state
        self.state_deletion_store = hs.get_datastores().state_deletion
        self.purge_events = hs.get_storage_controllers().purge_events

        self.room_id = "!room:test"
        self.get_success(
            self.main_store.store_room(
                self.room_id,
                room_creator_user_id="@creator:test",
                is_public=True,
                room_version=RoomVersions.V10,
            )
        )

    def _store(
        self,
        prev_group: int | None,
        delta_ids: StateMap[str] | None,
        current_state_ids: StateMap[str] | None = None,
    ) -> int:
        """Store a state group for `$event` in the test room and return its ID.
        The arguments are passed through to `store_state_group`."""
        return self.get_success(
            self.state_store.store_state_group(
                "$event",
                self.room_id,
                prev_group=prev_group,
                delta_ids=delta_ids,
                current_state_ids=current_state_ids,
            )
        )

    def _store_chain(self, length: int) -> tuple[list[int], list[StateMap[str]]]:
        """Store a full copy and then `length` groups in a line, where group `i`
        adds the membership of `@user{i}:test`. Returns the groups and the state
        of each. Skip groups are not in the list."""
        state: MutableStateMap[str] = {("m.room.create", ""): "$create"}
        groups = [self._store(None, None, state)]
        states: list[StateMap[str]] = [dict(state)]
        for i in range(1, length + 1):
            key = ("m.room.member", f"@user{i}:test")
            state[key] = f"$member{i}"
            groups.append(self._store(groups[-1], {key: state[key]}))
            states.append(dict(state))
        return groups, states

    def _read_states(self, groups: Collection[int]) -> dict[int, StateMap[str]]:
        """Return the full state of each of `groups`, read from the database."""
        return self.get_success(
            self.state_store._get_state_groups_from_groups(
                list(groups), StateFilter.all()
            )
        )

    def _edges(self) -> dict[int, int]:
        """Return every state group edge, as a map from group to previous group."""
        rows = cast(
            list[tuple[int, int]],
            self.get_success(
                self.state_store.db_pool.simple_select_list(
                    table="state_group_edges",
                    keyvalues=None,
                    retcols=("state_group", "prev_state_group"),
                )
            ),
        )
        return dict(rows)

    def _state_groups(self) -> tuple[dict[int, int | None], dict[int, int]]:
        """Return the skip chain position of every state group, and for every
        skip group the group it has the state of."""
        rows = cast(
            list[tuple[int, int | None, int | None]],
            self.get_success(
                self.state_store.db_pool.simple_select_list(
                    table="state_groups",
                    keyvalues=None,
                    retcols=("id", "chain_pos", "same_state_as"),
                )
            ),
        )
        positions = {group: chain_pos for group, chain_pos, _ in rows}
        same_state_as = {group: of for group, _, of in rows if of is not None}
        return positions, same_state_as

    def _delta(self, group: int) -> tuple[int | None, StateMap[str] | None]:
        """Return what `get_state_group_delta` reads from the database."""
        self.state_store.get_state_group_delta.invalidate((group,))
        delta = self.get_success(self.state_store.get_state_group_delta(group))
        return delta.prev_group, delta.delta_ids

    def _hops(self, edges: dict[int, int], group: int) -> int:
        """Return the number of edges from `group` to the root of its chain."""
        hops = 0
        while group in edges:
            group = edges[group]
            hops += 1
        return hops

    def test_random_chain(self) -> None:
        """Random appends and forks read back the state they were given, each
        group's chain is as short as its position allows, every delta is the one
        that was stored, and a group after the last position starts a new chain."""
        rng = random.Random(1)

        root = self._store(None, None, {("m.room.create", ""): "$create"})
        model: dict[int, StateMap[str]] = {root: {("m.room.create", ""): "$create"}}
        parent_of: dict[int, int] = {}
        delta_of: dict[int, StateMap[str]] = {}
        newest = root

        # Long enough to fill several chains of 64 positions.
        for i in range(300):
            # Mostly append to the newest group, sometimes fork from an older one.
            parent = newest if rng.random() < 0.9 else rng.choice(list(model))
            delta = {
                ("m.room.member", f"@user{rng.randrange(50)}:test"): f"$e{i}.{j}"
                for j in range(rng.randrange(1, 3))
            }
            group = self._store(parent, delta)
            model[group] = {**model[parent], **delta}
            parent_of[group] = parent
            delta_of[group] = delta
            if parent == newest:
                newest = group

        edges = self._edges()
        positions, same_state_as = self._state_groups()

        states = self._read_states(model.keys() | same_state_as.keys())
        for group in model:
            self.assertEqual(states[group], model[group], group)
        for skip_group, group in same_state_as.items():
            self.assertEqual(states[skip_group], model[group], skip_group)

        # The Postgres state query relies on IDs increasing along the edges.
        for group, prev_group in edges.items():
            self.assertLess(prev_group, group)

        self.assertEqual(positions[root], 0)
        new_chains = 0
        for group, parent in parent_of.items():
            chain_pos = positions[group]
            parent_pos = positions[parent]
            assert chain_pos is not None and parent_pos is not None

            if group not in edges:
                # A full copy, after the last position of the parent's chain.
                self.assertEqual((parent_pos, chain_pos), (63, 0))
                self.assertEqual(self._delta(group), (None, None))
                new_chains += 1
                continue

            if edges[group] == parent:
                self.assertEqual(chain_pos, parent_pos + 1)
            else:
                # Every fourth position is a skip group with the parent's state,
                # and the group is stored against that.
                skip_group = edges[group]
                self.assertEqual(same_state_as[skip_group], parent)
                self.assertEqual(positions[skip_group], parent_pos + 1)
                self.assertEqual(chain_pos, parent_pos + 2)

            self.assertNotEqual(chain_pos % 4, 0)
            self.assertEqual(self._hops(edges, group), _digit_sum(chain_pos))
            self.assertEqual(self._delta(group), (parent, delta_of[group]))

        for skip_group in same_state_as:
            chain_pos = positions[skip_group]
            assert chain_pos is not None
            self.assertEqual(chain_pos % 4, 0)
            self.assertEqual(self._hops(edges, skip_group), _digit_sum(chain_pos))

        self.assertGreater(len(same_state_as), 0)
        self.assertGreater(new_chains, 0)

    def _clear_positions(self, groups: Collection[int]) -> None:
        """Clear the positions of `groups`, which leaves them as an older
        Synapse would have written them."""
        self.get_success(
            self.state_store.db_pool.simple_update_many(
                table="state_groups",
                key_names=("id",),
                key_values=[(group,) for group in groups],
                value_names=("chain_pos",),
                value_values=[(None,) for _ in groups],
                desc="_clear_positions",
            )
        )

    def test_legacy_parent(self) -> None:
        """A group on top of a line of groups with no positions gets a skip
        group at position 4 that folds the line down to its full copy, which
        acts as position 0. It is a full copy if the line is too long."""
        # Write a line with no skip groups, as an older Synapse does.
        with patch("synapse.storage.databases.state.store.SKIP_CHAIN_LEVELS", (1000,)):
            legacy, legacy_states = self._store_chain(10)
        self._clear_positions(legacy)
        name = {("m.room.name", ""): "$name"}

        # On top of the full copy itself there is nothing to fold.
        on_root = self._store(legacy[0], name)
        # Six edges up the line.
        group = self._store(legacy[6], name)

        edges = self._edges()
        positions, same_state_as = self._state_groups()
        self.assertEqual((edges[on_root], positions[on_root]), (legacy[0], 1))

        skip_group = edges[group]
        self.assertEqual(same_state_as, {skip_group: legacy[6]})
        self.assertEqual(edges[skip_group], legacy[0])
        self.assertEqual((positions[skip_group], positions[group]), (4, 5))
        self.assertEqual(
            self._read_states([skip_group, group]),
            {skip_group: legacy_states[6], group: {**legacy_states[6], **name}},
        )
        self.assertEqual(self._delta(group), (legacy[6], name))

        # The line is left as it was.
        for i in range(1, 11):
            self.assertEqual(edges[legacy[i]], legacy[i - 1])
        self.assertEqual(self._read_states(legacy), dict(zip(legacy, legacy_states)))

        # With the walk limit at eight groups, a line of eight edges still folds
        # and a line of nine is a full copy.
        with patch("synapse.storage.databases.state.store.MAX_STATE_DELTA_HOPS", 8):
            folded = self._store(legacy[8], name)
            copy = self._store(legacy[9], name)

        edges = self._edges()
        positions, same_state_as = self._state_groups()
        self.assertEqual(same_state_as[edges[folded]], legacy[8])
        self.assertEqual(edges[edges[folded]], legacy[0])
        self.assertNotIn(copy, edges)
        self.assertEqual(positions[copy], 0)
        self.assertEqual(
            self._read_states([folded, copy]),
            {
                folded: {**legacy_states[8], **name},
                copy: {**legacy_states[9], **name},
            },
        )

    def test_random_chain_with_legacy_groups(self) -> None:
        """Random appends and forks, where some groups lose their position as if
        an older worker wrote them, read back the state they were given, and
        every group with a position is as close to the root as in a chain with
        no such groups."""
        rng = random.Random(2)

        root = self._store(None, None, {("m.room.create", ""): "$create"})
        model: dict[int, StateMap[str]] = {root: {("m.room.create", ""): "$create"}}
        parent_of: dict[int, int] = {}
        delta_of: dict[int, StateMap[str]] = {}
        legacy: set[int] = set()
        newest = root

        for i in range(300):
            parent = newest if rng.random() < 0.9 else rng.choice(list(model))
            delta = {
                ("m.room.member", f"@user{rng.randrange(50)}:test"): f"$e{i}.{j}"
                for j in range(rng.randrange(1, 3))
            }
            group = self._store(parent, delta)
            model[group] = {**model[parent], **delta}
            parent_of[group] = parent
            delta_of[group] = delta
            if parent == newest:
                newest = group

            # An older Synapse only writes a delta straight on top of its parent.
            if rng.random() < 0.3 and self._edges().get(group) == parent:
                self._clear_positions([group])
                legacy.add(group)

        edges = self._edges()
        positions, same_state_as = self._state_groups()
        self.assertGreater(len(legacy), 20)

        states = self._read_states(model.keys() | same_state_as.keys())
        for group in model:
            self.assertEqual(states[group], model[group], group)
        for skip_group, group in same_state_as.items():
            self.assertEqual(states[skip_group], model[group], skip_group)

        for group, prev_group in edges.items():
            self.assertLess(prev_group, group)

        for group, parent in parent_of.items():
            if group in edges:
                self.assertEqual(self._delta(group), (parent, delta_of[group]))

            # A group with a position is as close to the root as its position
            # allows, whatever it was written on top of. One without is a delta
            # on its parent.
            chain_pos = positions[group]
            if chain_pos is not None:
                self.assertEqual(self._hops(edges, group), _digit_sum(chain_pos))
            else:
                self.assertEqual(edges[group], parent)

    def test_reshaped_chain(self) -> None:
        """If something rewrites the chain's edges, a fold stops at the first
        group at or below its target and the state stays correct."""
        # Positions 0, 1, 2, 3, 5, 6 and 7. Position 4 is a skip group.
        groups, states = self._store_chain(6)

        # Rebase position 6 onto position 3, the way the state compressor might,
        # by copying position 5's rows into it.
        self.get_success(
            self.state_store.db_pool.simple_update_one(
                table="state_group_edges",
                keyvalues={"state_group": groups[5]},
                updatevalues={"prev_state_group": groups[3]},
            )
        )
        self.get_success(
            self.state_store.db_pool.simple_insert(
                table="state_groups_state",
                values={
                    "state_group": groups[5],
                    "room_id": self.room_id,
                    "type": "m.room.member",
                    "state_key": "@user4:test",
                    "event_id": "$member4",
                },
            )
        )

        # The skip group at position 8 has position 4 as its target. The walk
        # reaches position 3 first and stops there.
        delta = {("m.room.member", "@user7:test"): "$member7"}
        group = self._store(groups[6], delta)

        edges = self._edges()
        skip_group = edges[group]
        self.assertEqual(edges[skip_group], groups[3])
        self.assertEqual(
            self._read_states([skip_group, group]),
            {skip_group: states[6], group: {**states[6], **delta}},
        )

    @patch("synapse.storage.databases.state.store.MAX_STATE_DELTA_HOPS", 2)
    def test_walk_too_long(self) -> None:
        """A fold that walks past `MAX_STATE_DELTA_HOPS` groups stores a full
        copy and no skip group."""
        groups, states = self._store_chain(3)

        # The skip group at position 4 needs a walk of three groups to reach
        # position 0.
        delta = {("m.room.member", "@user4:test"): "$member4"}
        group = self._store(groups[3], delta)

        positions, same_state_as = self._state_groups()
        self.assertNotIn(group, self._edges())
        self.assertEqual(positions[group], 0)
        self.assertEqual(same_state_as, {})
        self.assertEqual(self._read_states([group])[group], {**states[3], **delta})

    def test_position_past_end(self) -> None:
        """A group on top of a position past the end of the chain, which larger
        levels wrote, is a full copy that starts a new chain."""
        groups, states = self._store_chain(2)
        self.get_success(
            self.state_store.db_pool.simple_update_one(
                table="state_groups",
                keyvalues={"id": groups[2]},
                updatevalues={"chain_pos": 100},
            )
        )

        delta = {("m.room.member", "@user3:test"): "$member3"}
        group = self._store(groups[2], delta)

        positions, _ = self._state_groups()
        self.assertNotIn(group, self._edges())
        self.assertEqual(positions[group], 0)
        self.assertEqual(self._read_states([group])[group], {**states[2], **delta})

    def test_fold_keeps_tombstones(self) -> None:
        """A skip group keeps a tombstone that one of the groups it folds holds,
        so the key stays absent although the group it is stored against has it."""
        # Positions 0 to 3. Nothing writes tombstones yet, so give position 2
        # one for the create event, which position 0 holds.
        groups, states = self._store_chain(3)
        db_pool = self.state_store.db_pool
        self.get_success(
            db_pool.runInteraction(
                "make_event_id_nullable",
                test_state_tombstones.StateTombstoneReadTestCase._make_event_id_nullable_txn,
            )
        )
        self.get_success(
            db_pool.simple_insert(
                table="state_groups_state",
                values={
                    "state_group": groups[2],
                    "room_id": self.room_id,
                    "type": "m.room.create",
                    "state_key": "",
                    "event_id": None,
                },
            )
        )
        expected = dict(states[3])
        del expected[("m.room.create", "")]

        # The skip group at position 4 folds positions 1 to 3.
        delta = {("m.room.member", "@user4:test"): "$member4"}
        group = self._store(groups[3], delta)

        edges = self._edges()
        skip_group = edges[group]
        self.assertEqual(edges[skip_group], groups[0])
        self.assertEqual(
            self._read_states([skip_group, group]),
            {skip_group: expected, group: {**expected, **delta}},
        )

    def test_delta_across_skip_group(self) -> None:
        """`get_state_group_delta` returns the delta a group was stored with and
        the group it was stored on top of, including for a group that is stored
        against a skip group."""
        groups, _ = self._store_chain(4)

        self.assertEqual(
            self._delta(groups[3]),
            (groups[2], {("m.room.member", "@user3:test"): "$member3"}),
        )

        # The fourth group is stored against a skip group, not the third group.
        _, same_state_as = self._state_groups()
        skip_group = self._edges()[groups[4]]
        self.assertEqual(same_state_as, {skip_group: groups[3]})
        delta = {("m.room.member", "@user4:test"): "$member4"}
        self.assertEqual(self._delta(groups[4]), (groups[3], delta))

        # Once the third group is deleted, the skip group stands in for it.
        self.get_success(
            self.state_store.db_pool.simple_delete_one(
                table="state_groups", keyvalues={"id": groups[3]}
            )
        )
        self.assertEqual(self._delta(groups[4]), (skip_group, delta))

    def _reference(self, groups: Collection[int]) -> None:
        """Give each of `groups` an event, which is what stops purging from
        deleting a state group."""
        self.get_success(
            self.main_store.db_pool.simple_insert_many(
                table="event_to_state_groups",
                keys=("event_id", "state_group"),
                values=[(f"$event{group}", group) for group in groups],
                desc="_reference",
            )
        )

    def _purge(self, groups: Collection[int]) -> set[int]:
        """Delete the groups that are unreferenced, searching from `groups`, the
        way purging history does. Returns the groups that are left."""
        to_delete = self.get_success(
            self.purge_events._find_unreferenced_groups(groups)
        )
        self.get_success(
            self.state_deletion_store.mark_state_groups_as_pending_deletion(to_delete)
        )
        self.reactor.advance(
            1 + self.state_deletion_store.DELAY_BEFORE_DELETION_MS / 1000
        )
        positions, _ = self._state_groups()
        return set(positions)

    def test_purge_keeps_skip_groups_in_use(self) -> None:
        """Purging keeps the skip groups that the remaining state groups need,
        and deletes them once nothing needs them."""
        # Positions 0 to 27. The skip groups at 8, 12, 20 and 24 are each stored
        # as a delta from the skip group before, and those at 4 and 16 as a
        # delta from position 0.
        groups, states = self._store_chain(21)
        edges = self._edges()
        positions, same_state_as = self._state_groups()
        by_pos = {chain_pos: group for group, chain_pos in positions.items()}
        self.assertEqual(
            sorted(positions[g] or 0 for g in same_state_as), list(range(4, 28, 4))
        )

        # Keep the groups at positions 22 to 27, as if the events of every
        # earlier group were purged.
        kept = groups[-5:]
        self.assertEqual([positions[g] for g in kept], [22, 23, 25, 26, 27])
        self._reference(kept)
        remaining = self._purge(groups[:-5])

        # The kept groups reach position 0 through position 21 and the skip
        # groups at 24, 20 and 16. Those are kept and nothing is de-deltaed.
        needed = {by_pos[pos] for pos in (0, 16, 20, 21, 24)}
        self.assertEqual(remaining, {*kept, *needed})
        self.assertEqual(self._read_states(kept), dict(zip(kept, states[-5:])))
        self.assertEqual(
            self._edges(), {g: prev for g, prev in edges.items() if g in remaining}
        )

        # Once the last groups go, so does every skip group.
        self.get_success(
            self.main_store.db_pool.runInteraction(
                "delete_references",
                lambda txn: txn.execute("DELETE FROM event_to_state_groups"),
            )
        )
        self.assertEqual(self._purge(kept), set())

    def test_purge_unreferenced_group_on_skip_group(self) -> None:
        """Purging deletes an unreferenced group that is stored against a skip
        group, which is the only group it has an edge to."""
        # Positions 0 to 3, then two groups on top of position 3. Each gets a
        # skip group at position 4.
        groups, states = self._store_chain(3)
        used_delta = {("m.room.name", ""): "$used"}
        used = self._store(groups[3], used_delta)
        unused = self._store(groups[3], {("m.room.name", ""): "$unused"})
        edges = self._edges()
        _, same_state_as = self._state_groups()
        self.assertEqual(
            same_state_as, {edges[used]: groups[3], edges[unused]: groups[3]}
        )

        # Only one of the two has an event. Its skip group is a delta from
        # position 0.
        self._reference([used])
        remaining = self._purge(groups)

        self.assertEqual(remaining, {used, edges[used], groups[0]})
        self.assertEqual(self._read_states([used])[used], {**states[3], **used_delta})

    def _create_room_groups(
        self,
    ) -> tuple[str, str, list[tuple[int, int | None, int | None]]]:
        """Create a room, and return its ID, the creator's access token and its
        state groups as (id, chain_pos, same_state_as), in ID order."""
        user_id = self.register_user("user", "pass")
        tok = self.login("user", "pass")
        room_id = self.helper.create_room_as(user_id, tok=tok)
        return room_id, tok, self._room_groups(room_id)

    def _room_groups(self, room_id: str) -> list[tuple[int, int | None, int | None]]:
        rows = cast(
            list[tuple[int, int | None, int | None]],
            self.get_success(
                self.state_store.db_pool.simple_select_list(
                    table="state_groups",
                    keyvalues={"room_id": room_id},
                    retcols=("id", "chain_pos", "same_state_as"),
                )
            ),
        )
        return sorted(rows)

    def test_batched(self) -> None:
        """Room creation stores most of its state groups in a batch. With levels
        of 4 the batch reaches position 4, where it inserts a skip group, as
        `store_state_group` would."""
        _, _, created = self._create_room_groups()
        edges = self._edges()

        # Every group is on the chain, as few edges from the root as its
        # position allows, and IDs increase along the edges.
        for state_group, chain_pos, _ in created:
            assert chain_pos is not None
            self.assertEqual(self._hops(edges, state_group), _digit_sum(chain_pos))
            if state_group in edges:
                self.assertLess(edges[state_group], state_group)

        # Room creation stores three groups before a batch of more than one, so
        # the batch has a skip group at 4, with the state of the group before.
        skip_groups = [
            (state_group, chain_pos, same_state_as)
            for state_group, chain_pos, same_state_as in created
            if same_state_as is not None
        ]
        self.assertEqual([chain_pos for _, chain_pos, _ in skip_groups], [4])
        (skip_id, _, same_state_as) = skip_groups[0]
        states = self._read_states([skip_id, same_state_as])
        self.assertEqual(states[skip_id], states[same_state_as])

    @patch("synapse.storage.databases.state.store.MAX_STATE_DELTA_HOPS", 1)
    def test_batched_full_copy(self) -> None:
        """A batch that cannot store a group as a delta, here because the walk
        for the skip group at 4 passes `MAX_STATE_DELTA_HOPS` groups, stores a
        full copy from the state map it was given."""
        _, _, created = self._create_room_groups()
        edges = self._edges()

        # The empty state before the create event, and one from the batch.
        full_copies = [
            state_group for state_group, _, _ in created if state_group not in edges
        ]
        self.assertEqual(len(full_copies), 2)
        self.assertEqual(
            [
                chain_pos
                for state_group, chain_pos, _ in created
                if state_group in full_copies
            ],
            [0, 0],
        )

        # Each event's group has the state of the one before it, plus the event.
        event_groups = [state_group for state_group, _, same in created if same is None]
        states = self._read_states(event_groups)
        for before, after in zip(event_groups, event_groups[1:]):
            self.assertEqual(len(states[after].items() - states[before].items()), 1)
            self.assertLessEqual(states[before].keys(), states[after].keys())

    def test_batched_on_chain(self) -> None:
        """With the real levels, room creation's batch stays below 32, so every
        group in it is on the chain, and the next state change is a plain delta
        at the next position."""
        with patch(
            "synapse.storage.databases.state.store.SKIP_CHAIN_LEVELS",
            SKIP_CHAIN_LEVELS,
        ):
            room_id, tok, created = self._create_room_groups()
            positions = [chain_pos for _, chain_pos, _ in created]
            self.assertEqual(positions, list(range(len(created))))
            edges = self._edges()
            ids = [state_group for state_group, _, _ in created]
            self.assertEqual([edges[g] for g in ids[1:]], ids[:-1])

            self.helper.send_state(room_id, "m.room.name", {"name": "name"}, tok=tok)

            ((new_id, new_pos, same_state_as),) = self._room_groups(room_id)[
                len(created) :
            ]
            self.assertIsNone(same_state_as)
            self.assertEqual(new_pos, len(created))
            self.assertEqual(self._edges()[new_id], ids[-1])


class SkipTargetTestCase(TestCase):
    def test_skip_target(self) -> None:
        """With the real levels, the target reduces the lowest non-zero base-32
        digit by one."""
        self.assertEqual(SKIP_CHAIN_LEVELS, (32, 32, 32))
        for chain_pos, target in [
            (1, 0),
            (31, 30),
            (32, 0),
            (33, 32),
            (64, 32),
            (1024, 0),
            (1056, 1024),
            (2048, 1024),
            (32767, 32766),
        ]:
            self.assertEqual(_skip_target(chain_pos), target, chain_pos)
