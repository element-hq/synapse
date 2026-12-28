#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2021 The Matrix.org Foundation C.I.C.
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

import itertools
import logging
import re
from typing import TYPE_CHECKING, Iterable, Optional, Sequence

import attr

from twisted.internet.defer import Deferred

from synapse.api.constants import (
    EventContentFields,
    EventTypes,
    HistoryVisibility,
    JoinRules,
    Membership,
    RoomTypes,
)
from synapse.api.errors import (
    Codes,
    NotFoundError,
    StoreError,
    SynapseError,
    UnstableSpecAuthError,
    UnsupportedRoomVersionError,
)
from synapse.api.ratelimiting import Ratelimiter
from synapse.config.ratelimiting import RatelimitSettings
from synapse.events import EventBase
from synapse.logging.context import make_deferred_yieldable, run_in_background
from synapse.storage.databases.main.state import RoomHierarchyState
from synapse.types import JsonDict, JsonMapping, Requester, StateMap, StrCollection
from synapse.types.state import StateFilter
from synapse.util import unwrapFirstError
from synapse.util.async_helpers import concurrently_execute, gather_results
from synapse.util.caches.response_cache import ResponseCache

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

# number of rooms to return. We'll stop once we hit this limit.
MAX_ROOMS = 50

# max number of events to return per room.
MAX_ROOMS_PER_SPACE = 50

# max number of federation servers to hit per room
MAX_SERVERS_PER_SPACE = 3

# number of upcoming rooms whose summaries (local DB reads or remote federation
# requests) are fetched concurrently, ahead of the strictly-ordered traversal.
PREFETCH_SUMMARIES = 10

# how many of a space's children are summarised at once when responding to a
# federation hierarchy request.
CHILD_SUMMARY_CONCURRENCY = 10


@attr.s(slots=True, frozen=True, auto_attribs=True)
class _PaginationKey:
    """The key used to find unique pagination session."""

    # The first three entries match the request parameters (and cannot change
    # during a pagination session).
    room_id: str
    suggested_only: bool
    max_depth: int | None
    # The randomly generated token.
    token: str


@attr.s(slots=True, frozen=True, auto_attribs=True)
class _PaginationSession:
    """The information that is stored for pagination."""

    # The time the pagination session was created, in milliseconds.
    creation_time_ms: int
    # The queue of rooms which are still to process.
    room_queue: list["_RoomQueueEntry"]
    # A set of rooms which have been processed.
    processed_rooms: set[str]


class RoomSummaryHandler:
    # A unique key used for pagination sessions for the room hierarchy endpoint.
    _PAGINATION_SESSION_TYPE = "room_hierarchy_pagination"

    # The time a pagination session remains valid for.
    _PAGINATION_SESSION_VALIDITY_PERIOD_MS = 5 * 60 * 1000

    def __init__(self, hs: "HomeServer"):
        self.hs = hs
        self.server_name = hs.hostname
        self._event_auth_handler = hs.get_event_auth_handler()
        self._store = hs.get_datastores().main
        self._storage_controllers = hs.get_storage_controllers()
        self._event_serializer = hs.get_event_client_serializer()
        self._server_name = hs.hostname
        self._federation_client = hs.get_federation_client()
        self._ratelimiter = Ratelimiter(
            store=self._store,
            clock=hs.get_clock(),
            cfg=RatelimitSettings("<room summary>", per_second=5, burst_count=10),
        )

        # If a user tries to fetch the same page multiple times in quick succession,
        # only process the first attempt and return its result to subsequent requests.
        self._pagination_response_cache: ResponseCache[
            tuple[
                str,
                str,
                bool,
                bool,
                bool,
                int | None,
                int | None,
                str | None,
                tuple[str, ...] | None,
            ]
        ] = ResponseCache(
            clock=hs.get_clock(),
            name="get_room_hierarchy",
            server_name=self.server_name,
        )

    async def get_room_hierarchy(
        self,
        requester: Requester,
        requested_room_id: str,
        suggested_only: bool = False,
        omit_remote_room_hierarchy: bool = False,
        admin_skip_room_visibility_check: bool = False,
        max_depth: int | None = None,
        limit: int | None = None,
        from_token: str | None = None,
        remote_room_hosts: tuple[str, ...] | None = None,
    ) -> JsonDict:
        """
        Implementation of the room hierarchy C-S API.

        Args:
            requester: The user ID of the user making this request.
            requested_room_id: The room ID to start the hierarchy at (the "root" room).
            suggested_only: Whether we should only return children with the "suggested"
                flag set.
            omit_remote_room_hierarchy: Whether to skip reaching out over
                federation to get information on rooms which the server
                is not currently joined to
            admin_skip_room_visibility_check: Whether to skip checking if the room can
                be accessed by the requester, used for the admin endpoints.
            max_depth: The maximum depth in the tree to explore, must be a
                non-negative integer.

                0 would correspond to just the root room, 1 would include just
                the root room's children, etc.
            limit: An optional limit on the number of rooms to return per
                page. Must be a positive integer.
            from_token: An optional pagination token.
            remote_room_hosts: An optional list of remote homeserver server names. If defined,
                each host will be used to try and fetch the room hierarchy. Must be a tuple so
                that it can be hashed by the `RoomSummaryHandler._pagination_response_cache`.

        Returns:
            The JSON hierarchy dictionary.
        """
        await self._ratelimiter.ratelimit(requester)

        # If a user tries to fetch the same page multiple times in quick succession,
        # only process the first attempt and return its result to subsequent requests.
        #
        # This is due to the pagination process mutating internal state, attempting
        # to process multiple requests for the same page will result in errors.
        return await self._pagination_response_cache.wrap(
            (
                requester.user.to_string(),
                requested_room_id,
                suggested_only,
                omit_remote_room_hierarchy,
                admin_skip_room_visibility_check,
                max_depth,
                limit,
                from_token,
                remote_room_hosts,
            ),
            self._get_room_hierarchy,
            requester.user.to_string(),
            requested_room_id,
            suggested_only,
            omit_remote_room_hierarchy,
            admin_skip_room_visibility_check,
            max_depth,
            limit,
            from_token,
            remote_room_hosts,
        )

    async def _get_room_hierarchy(
        self,
        requester: str,
        requested_room_id: str,
        suggested_only: bool = False,
        omit_remote_room_hierarchy: bool = False,
        admin_skip_room_visibility_check: bool = False,
        max_depth: int | None = None,
        limit: int | None = None,
        from_token: str | None = None,
        remote_room_hosts: tuple[str, ...] | None = None,
    ) -> JsonDict:
        """See docstring for SpaceSummaryHandler.get_room_hierarchy."""

        # If the room is available locally, quickly check that the user can access it.
        local_room = await self._store.is_host_joined(
            requested_room_id, self._server_name
        )
        if not admin_skip_room_visibility_check:
            if local_room and not await self._is_local_room_accessible(
                requested_room_id, requester
            ):
                raise UnstableSpecAuthError(
                    403,
                    "User %s not in room %s, and room previews are disabled"
                    % (requester, requested_room_id),
                    errcode=Codes.NOT_JOINED,
                )

        if not local_room and not omit_remote_room_hierarchy:
            room_hierarchy = await self._summarize_remote_room_hierarchy(
                _RoomQueueEntry(requested_room_id, remote_room_hosts or ()),
                False,
            )
            root_room_entry = room_hierarchy[0]
            if not root_room_entry or not await self._is_remote_room_accessible(
                requester, requested_room_id, root_room_entry.room
            ):
                if not admin_skip_room_visibility_check:
                    raise UnstableSpecAuthError(
                        403,
                        "User %s not in room %s, and room previews are disabled"
                        % (requester, requested_room_id),
                        errcode=Codes.NOT_JOINED,
                    )

        # If this is continuing a previous session, pull the persisted data.
        if from_token:
            try:
                pagination_session = await self._store.get_session(
                    session_type=self._PAGINATION_SESSION_TYPE,
                    session_id=from_token,
                )
            except StoreError:
                raise SynapseError(400, "Unknown pagination token", Codes.INVALID_PARAM)

            # If the requester, room ID, suggested-only, max depth,
            # omit_remote_room_hierarchy, or admin_skip_room_visibility_check
            # were modified the session is invalid.
            if (
                requester != pagination_session["requester"]
                or requested_room_id != pagination_session["room_id"]
                or suggested_only != pagination_session["suggested_only"]
                or max_depth != pagination_session["max_depth"]
                or omit_remote_room_hierarchy
                != pagination_session["omit_remote_room_hierarchy"]
                or admin_skip_room_visibility_check
                != pagination_session["admin_skip_room_visibility_check"]
            ):
                raise SynapseError(400, "Unknown pagination token", Codes.INVALID_PARAM)

            # Load the previous state.
            room_queue = [
                _RoomQueueEntry(*fields) for fields in pagination_session["room_queue"]
            ]
            processed_rooms = set(pagination_session["processed_rooms"])
        else:
            # The queue of rooms to process, the next room is last on the stack.
            room_queue = [_RoomQueueEntry(requested_room_id, remote_room_hosts or ())]

            # Rooms we have already processed.
            processed_rooms = set()

        rooms_result: list[JsonDict] = []

        # Cap the limit to a server-side maximum.
        if limit is None:
            limit = MAX_ROOMS
        else:
            limit = min(limit, MAX_ROOMS)

        # Prefetched summaries for upcoming rooms, keyed by room ID. The next rooms
        # in traversal order sit at the top of the stack, so their summaries (DB
        # reads for local rooms, federation requests for remote subspaces) can be
        # fetched concurrently while results are still emitted strictly in
        # traversal order. Values are ("ok", result) / ("err", exception) so that a
        # prefetch which is never consumed (page limit hit first) cannot produce an
        # unhandled error.
        #
        # The queue entry a summary was computed for is kept alongside it: the
        # same room can be queued more than once (linked from two spaces; the
        # queue is only deduplicated when popped), each entry carrying the
        # via/depth to summarise that edge with, and an entry queued later can
        # be popped first. A prefetch is therefore only usable by the very entry
        # it was started for.
        prefetched: dict[str, tuple[_RoomQueueEntry, "Deferred"]] = {}

        async def prefetch(
            entry: _RoomQueueEntry,
        ) -> tuple[str, object]:
            try:
                return (
                    "ok",
                    await self._summarize_queue_entry(
                        entry,
                        requester,
                        suggested_only,
                        max_depth,
                        omit_remote_room_hierarchy,
                        admin_skip_room_visibility_check,
                    ),
                )
            except Exception as e:
                return ("err", e)

        # Iterate through the queue until we reach the limit or run out of
        # rooms to include.
        while room_queue and len(rooms_result) < limit:
            # Kick off summary fetches for the next few rooms in traversal
            # order, but never for more rooms than are still needed to fill the
            # page, as each one may be a federation request.
            #
            # Some may still go unused: the children of a space are processed
            # before its already-prefetched siblings, and may fill the page.
            window = min(PREFETCH_SUMMARIES, limit - len(rooms_result))
            # NB reversed(): the queue is a stack, so the LAST entries are
            # processed first, and prefetching them in that order means the
            # entry that is popped next is the one whose summary is furthest
            # along.
            for upcoming in reversed(room_queue[-window:]):
                if (
                    upcoming.room_id in processed_rooms
                    or upcoming.room_id in prefetched
                ):
                    continue

                deferred: "Deferred"
                if upcoming is room_queue[-1]:
                    # This entry is popped and awaited immediately below, so it
                    # can safely run in the request's logcontext.
                    deferred = run_in_background(prefetch, upcoming)
                else:
                    # We may return (or raise) without waiting for this one, so
                    # it needs its own logcontext: the request's must not be
                    # used once the request has finished. We neither wait for
                    # unused prefetches (a slow remote server would hold up the
                    # response) nor cancel them (the federation client would
                    # treat that as a failure of the remote server).
                    deferred = self.hs.run_as_background_process(
                        "room_hierarchy_prefetch", prefetch, upcoming
                    )
                prefetched[upcoming.room_id] = (upcoming, deferred)

            queue_entry = room_queue.pop()
            room_id = queue_entry.room_id
            current_depth = queue_entry.depth
            if room_id in processed_rooms:
                # already done this room
                continue

            logger.debug("Processing room %s", room_id)

            # Only use a prefetch that was started for THIS entry: another
            # entry for the same room carries a different via/depth, and would
            # summarise a different edge. Any other prefetch is discarded (its
            # errors are already captured in its result tuple).
            prefetch_entry, prefetch_deferred = prefetched.pop(room_id, (None, None))
            if prefetch_entry is not queue_entry or prefetch_deferred is None:
                prefetch_deferred = run_in_background(prefetch, queue_entry)
            status, value = await make_deferred_yieldable(prefetch_deferred)
            if status == "err":
                assert isinstance(value, Exception)
                raise value
            assert isinstance(value, tuple)
            (
                room_entry,
                children_room_entries,
                inaccessible_children,
                is_remote,
            ) = value

            # Ensure a remote room is accessible to the requester (and not just
            # the homeserver).
            if (
                is_remote
                and room_entry
                and not await self._is_remote_room_accessible(
                    requester, room_id, room_entry.room
                )
            ):
                room_entry = None

            # This room has been processed and should be ignored if it appears
            # elsewhere in the hierarchy.
            processed_rooms.add(room_id)

            # There may or may not be a room entry based on whether it is
            # inaccessible to the requesting user.
            if room_entry:
                # Add the room (including the stripped m.space.child events).
                rooms_result.append(room_entry.as_json())

                # If this room is not at the max-depth, check if there are any
                # children to process.
                if max_depth is None or current_depth < max_depth:
                    # The children get added in reverse order so that the next
                    # room to process, according to the ordering, is the last
                    # item in the list.
                    room_queue.extend(
                        _RoomQueueEntry(
                            ev["state_key"],
                            ev["content"]["via"],
                            current_depth + 1,
                            children_room_entries.get(ev["state_key"]),
                        )
                        for ev in reversed(room_entry.children_state_events)
                        if ev["type"] == EventTypes.SpaceChild
                        and ev["state_key"] not in inaccessible_children
                    )

        result: JsonDict = {"rooms": rooms_result}

        # If there's additional data, generate a pagination token (and persist state).
        if room_queue:
            result["next_batch"] = await self._store.create_session(
                session_type=self._PAGINATION_SESSION_TYPE,
                value={
                    # Information which must be identical across pagination.
                    "requester": requester,
                    "room_id": requested_room_id,
                    "suggested_only": suggested_only,
                    "max_depth": max_depth,
                    "omit_remote_room_hierarchy": omit_remote_room_hierarchy,
                    "admin_skip_room_visibility_check": admin_skip_room_visibility_check,
                    # The stored state.
                    "room_queue": [
                        attr.astuple(room_entry) for room_entry in room_queue
                    ],
                    "processed_rooms": list(processed_rooms),
                },
                expiry_ms=self._PAGINATION_SESSION_VALIDITY_PERIOD_MS,
            )

        return result

    async def _summarize_queue_entry(
        self,
        entry: "_RoomQueueEntry",
        requester: str,
        suggested_only: bool,
        max_depth: int | None,
        omit_remote_room_hierarchy: bool,
        admin_skip_room_visibility_check: bool,
    ) -> tuple[Optional["_RoomEntry"], dict[str, JsonDict], set[str], bool]:
        """Fetch the summary for one hierarchy queue entry.

        Returns (room entry, child summaries received over federation, children
        known to be inaccessible over federation, whether the room is remote).
        The remote-room *requester* accessibility check is left to the caller.
        """
        # If the room is known locally, summarise it!
        is_in_room = await self._store.is_host_joined(entry.room_id, self._server_name)
        if is_in_room:
            room_entry = await self._summarize_local_room(
                requester,
                None,
                entry.room_id,
                suggested_only,
                admin_skip_room_visibility_check=admin_skip_room_visibility_check,
            )
            return room_entry, {}, set(), False

        # Otherwise, a previous call might have included information for this
        # room. It can be used if either:
        #
        # 1. The room is not a space.
        # 2. The maximum depth has been achieved (since no children
        #    information is needed).
        if entry.remote_room and (
            entry.remote_room.get("room_type") != RoomTypes.SPACE
            or (max_depth is not None and entry.depth >= max_depth)
        ):
            return _RoomEntry(entry.room_id, entry.remote_room), {}, set(), True

        # If the above isn't true, attempt to fetch the room information over
        # federation.
        if not omit_remote_room_hierarchy:
            (
                room_entry,
                children_room_entries,
                inaccessible_children,
            ) = await self._summarize_remote_room_hierarchy(entry, suggested_only)
            return room_entry, children_room_entries, inaccessible_children, True

        return None, {}, set(), True

    async def get_federation_hierarchy(
        self,
        origin: str,
        requested_room_id: str,
        suggested_only: bool,
    ) -> JsonDict:
        """
        Implementation of the room hierarchy Federation API.

        This is similar to get_room_hierarchy, but does not recurse into the space.
        It also considers whether anyone on the server may be able to access the
        room, as opposed to whether a specific user can.

        Args:
            origin: The server requesting the spaces summary.
            requested_room_id: The room ID to start the hierarchy at (the "root" room).
            suggested_only: whether we should only return children with the "suggested"
                flag set.

        Returns:
            The JSON hierarchy dictionary.
        """
        root_room_entry = await self._summarize_local_room(
            None, origin, requested_room_id, suggested_only
        )
        if root_room_entry is None:
            # Room is inaccessible to the requesting server.
            raise SynapseError(404, "Unknown room: %s" % (requested_room_id,))

        children_rooms_result: list[JsonDict] = []
        inaccessible_children: list[str] = []

        child_ids: list[str] = []
        for child_room in itertools.islice(
            root_room_entry.children_state_events, MAX_ROOMS_PER_SPACE
        ):
            room_id = child_room.get("state_key")
            assert isinstance(room_id, str)
            child_ids.append(room_id)

        summaries: list[tuple[str, Optional["_RoomEntry"]] | None] = [None] * len(
            child_ids
        )

        async def summarize_child(indexed_room_id: tuple[int, str]) -> None:
            index, room_id = indexed_room_id
            # If the room is unknown, skip it.
            if not await self._store.is_host_joined(room_id, self._server_name):
                return
            summaries[index] = (
                room_id,
                await self._summarize_local_room(
                    None, origin, room_id, suggested_only, include_children=False
                ),
            )

        # Summarise each child (but not its children) concurrently, adding them
        # to the response in their original order. This endpoint is reachable by
        # any federating server and each summary itself fans out, so cap how
        # many run at once rather than issuing all MAX_ROOMS_PER_SPACE at once.
        await concurrently_execute(
            summarize_child, list(enumerate(child_ids)), CHILD_SUMMARY_CONCURRENCY
        )

        for result in summaries:
            if result is None:
                continue
            room_id, room_entry = result
            # If the room is accessible, include it in the results.
            #
            # Note that only the room summary (without information on children)
            # is included in the summary.
            if room_entry:
                children_rooms_result.append(room_entry.room)
            #  Otherwise, note that the requesting server shouldn't bother
            #  trying to summarize this room - they do not have access to it.
            else:
                inaccessible_children.append(room_id)

        return {
            # Include the requested room (including the stripped children events).
            "room": root_room_entry.as_json(),
            "children": children_rooms_result,
            "inaccessible_children": inaccessible_children,
        }

    async def _summarize_local_room(
        self,
        requester: str | None,
        origin: str | None,
        room_id: str,
        suggested_only: bool,
        include_children: bool = True,
        admin_skip_room_visibility_check: bool = False,
    ) -> Optional["_RoomEntry"]:
        """
        Generate a room entry and a list of event entries for a given room.

        Args:
            requester:
                The user requesting the summary, if it is a local request. None
                if this is a federation request.
            origin:
                The server requesting the summary, if it is a federation request.
                None if this is a local request.
            room_id: The room ID to summarize.
            suggested_only: True if only suggested children should be returned.
                Otherwise, all children are returned.
            include_children:
                Whether to include the events of any children.
            admin_skip_room_visibility_check: Whether to skip checking if the room
                can be accessed by the requester, used for the admin endpoints.

        Returns:
            A room entry if the room should be returned. None, otherwise.
        """

        # Fast path: serve the entry entirely from the cached room hierarchy
        # state + room stats (both invalidated when the underlying data
        # changes), so a warm request does no DB work at all. Partial-state
        # rooms fall back to the uncached path, as their cached current state
        # may be incomplete; unknown rooms fall back for the pending-invite
        # handling.
        #
        # The per-room lookups are independent, so run them (including warming
        # the room-stats / room-version caches read later in this path)
        # concurrently: on a cold cache a serial chain here would otherwise
        # undo the traversal-level parallelism on latency-bound deployments.
        async def prime_room_version() -> None:
            try:
                await self._store.get_room_version(room_id)
            except (NotFoundError, UnsupportedRoomVersionError):
                pass

        is_partial_state, hierarchy_state, stats, _ = await make_deferred_yieldable(
            gather_results(
                (
                    # NB lambdas as run_in_background's typing rejects @cached methods.
                    run_in_background(
                        lambda: self._store.is_partial_state_room(room_id)
                    ),
                    run_in_background(
                        lambda: self._store.get_room_hierarchy_state(room_id)
                    ),
                    run_in_background(lambda: self._store.get_room_with_stats(room_id)),
                    run_in_background(prime_room_version),
                ),
                consumeErrors=True,
            )
        ).addErrback(unwrapFirstError)
        if is_partial_state:
            # The value cached just now may have been computed from partial
            # state: drop it and use the uncached path (which resolves state
            # via the storage controllers).
            self._store.get_room_hierarchy_state.invalidate((room_id,))
            hierarchy_state = None
        if hierarchy_state is None:
            return await self._summarize_local_room_uncached(
                requester,
                origin,
                room_id,
                suggested_only,
                include_children,
                admin_skip_room_visibility_check,
            )

        if stats is None:
            # We have state for the room but no row in the rooms table, so there
            # is nothing to summarise. _build_room_entry would assert.
            logger.info("room %s has no room entry, omitting from summary", room_id)
            return None

        if (
            not admin_skip_room_visibility_check
            and not await self._is_local_room_accessible_from_summary(
                room_id, hierarchy_state, requester, origin
            )
        ):
            return None

        room_entry = await self._build_room_entry(
            room_id, hierarchy_state.join_rules_state_ids
        )

        # If the room is not a space return just the room information.
        if room_entry.get("room_type") != RoomTypes.SPACE or not include_children:
            return _RoomEntry(room_id, room_entry)

        child_events = sorted(
            filter(_stripped_child_has_valid_via, hierarchy_state.children),
            key=_stripped_child_comparison_key,
        )
        if suggested_only:
            child_events = [
                e for e in child_events if e["content"].get("suggested") is True
            ]
        return _RoomEntry(room_id, room_entry, child_events)

    async def _summarize_local_room_uncached(
        self,
        requester: str | None,
        origin: str | None,
        room_id: str,
        suggested_only: bool,
        include_children: bool = True,
        admin_skip_room_visibility_check: bool = False,
    ) -> Optional["_RoomEntry"]:
        """The uncached path of `_summarize_local_room` (see its docstring):
        used for partial-state rooms and rooms with no local state.
        """
        # A single filtered current-state fetch covers the accessibility check,
        # the restricted-join-rules lookup in _build_room_entry AND the
        # space-child edges, instead of three separate (and, for the child
        # events, previously unfiltered) current-state fetches per room.
        event_types: list[tuple[str, str | None]] = [
            (EventTypes.JoinRules, ""),
            (EventTypes.RoomHistoryVisibility, ""),
        ]
        if requester:
            event_types.append((EventTypes.Member, requester))
        if include_children:
            event_types.append((EventTypes.SpaceChild, None))
        state_ids = await self._storage_controllers.state.get_current_state_ids(
            room_id, state_filter=StateFilter.from_types(event_types)
        )

        if (
            not admin_skip_room_visibility_check
            and not await self._is_local_room_accessible(
                room_id, requester, origin, state_ids
            )
        ):
            return None

        room_entry = await self._build_room_entry(room_id, state_ids)

        # If the room is not a space return just the room information.
        if room_entry.get("room_type") != RoomTypes.SPACE or not include_children:
            return _RoomEntry(room_id, room_entry)

        # Otherwise, look for child rooms/spaces.
        child_events = await self._get_child_events(room_id, state_ids)

        if suggested_only:
            # we only care about suggested children
            child_events = filter(_is_suggested_child_event, child_events)

        stripped_events: list[JsonDict] = [
            {
                "type": e.type,
                "state_key": e.state_key,
                "content": e.content,
                "sender": e.sender,
                "origin_server_ts": e.origin_server_ts,
            }
            for e in child_events
        ]
        return _RoomEntry(room_id, room_entry, stripped_events)

    async def _summarize_remote_room_hierarchy(
        self, room: "_RoomQueueEntry", suggested_only: bool
    ) -> tuple[Optional["_RoomEntry"], dict[str, JsonDict], set[str]]:
        """
        Request room entries and a list of event entries for a given room by querying a remote server.

        Args:
            room: The room to summarize.
            suggested_only: True if only suggested children should be returned.
                Otherwise, all children are returned.

        Returns:
            A tuple of:
                The room entry.
                Partial room data return over federation.
                A set of inaccessible children room IDs.
        """
        room_id = room.room_id
        logger.info("Requesting summary for %s via %s", room_id, room.via)

        via = itertools.islice(room.via, MAX_SERVERS_PER_SPACE)
        try:
            (
                room_response,
                children_state_events,
                children,
                inaccessible_children,
            ) = await self._federation_client.get_room_hierarchy(
                via,
                room_id,
                suggested_only=suggested_only,
            )
        except Exception as e:
            logger.warning(
                "Unable to get hierarchy of %s via federation: %s",
                room_id,
                e,
                exc_info=logger.isEnabledFor(logging.DEBUG),
            )
            return None, {}, set()

        # Map the children to their room ID.
        children_by_room_id = {
            c["room_id"]: c
            for c in children
            if "room_id" in c and isinstance(c["room_id"], str)
        }

        return (
            _RoomEntry(room_id, room_response, children_state_events),
            children_by_room_id,
            set(inaccessible_children),
        )

    async def _is_local_room_accessible(
        self,
        room_id: str,
        requester: str | None,
        origin: str | None = None,
        state_ids: StateMap[str] | None = None,
    ) -> bool:
        """
        Calculate whether the room should be shown to the requester.

        It should return true if:

        * The requesting user is joined or can join the room (per MSC3173); or
        * The origin server has any user that is joined or can join the room; or
        * The history visibility is set to world readable.

        Args:
            room_id: The room ID to check accessibility of.
            requester:
                The user making the request, if it is a local request.
                None if this is a federation request.
            origin:
                The server making the request, if it is a federation request.
                None if this is a local request.

        Returns:
             True if the room is accessible to the requesting user or server.
        """
        if state_ids is None:
            event_types = [
                (EventTypes.JoinRules, ""),
                (EventTypes.RoomHistoryVisibility, ""),
            ]
            if requester:
                event_types.append((EventTypes.Member, requester))

            state_ids = await self._storage_controllers.state.get_current_state_ids(
                room_id, state_filter=StateFilter.from_types(event_types)
            )

        # If there's no state for the room, it isn't known.
        if not state_ids:
            # The user might have a pending invite for the room.
            if requester and await self._store.get_invite_for_local_user_in_room(
                requester, room_id
            ):
                return True

            logger.info("room %s is unknown, omitting from summary", room_id)
            return False

        try:
            room_version = await self._store.get_room_version(room_id)
        except UnsupportedRoomVersionError:
            # If a room with an unsupported room version is encountered, ignore
            # it to avoid breaking the entire summary response.
            return False

        # Include the room if it has join rules of public or knock.
        join_rules_event_id = state_ids.get((EventTypes.JoinRules, ""))
        if join_rules_event_id:
            join_rules_event = await self._store.get_event(join_rules_event_id)
            join_rule = join_rules_event.content.get("join_rule")
            if (
                join_rule == JoinRules.PUBLIC
                or (room_version.knock_join_rule and join_rule == JoinRules.KNOCK)
                or (
                    room_version.knock_restricted_join_rule
                    and join_rule == JoinRules.KNOCK_RESTRICTED
                )
            ):
                return True

        # Include the room if it is peekable.
        hist_vis_event_id = state_ids.get((EventTypes.RoomHistoryVisibility, ""))
        if hist_vis_event_id:
            hist_vis_ev = await self._store.get_event(hist_vis_event_id)
            hist_vis = hist_vis_ev.content.get("history_visibility")
            if hist_vis == HistoryVisibility.WORLD_READABLE:
                return True

        # Otherwise we need to check information specific to the user or server.

        # If we have an authenticated requesting user, check if they are a member
        # of the room (or can join the room).
        if requester:
            member_event_id = state_ids.get((EventTypes.Member, requester), None)

            # If they're in the room they can see info on it.
            if member_event_id:
                member_event = await self._store.get_event(member_event_id)
                if member_event.membership in (Membership.JOIN, Membership.INVITE):
                    return True

            # Otherwise, check if they should be allowed access via membership in a space.
            if await self._event_auth_handler.has_restricted_join_rules(
                state_ids, room_version
            ):
                (
                    allowed_rooms,
                    _,
                ) = await self._event_auth_handler.get_rooms_that_allow_join(state_ids)
                if await self._event_auth_handler.is_user_in_rooms(
                    allowed_rooms, requester
                ):
                    return True

        # If this is a request over federation, check if the host is in the room or
        # has a user who could join the room.
        elif origin:
            if await self._event_auth_handler.is_host_in_room(
                room_id, origin
            ) or await self._store.is_host_invited(room_id, origin):
                return True

            # Alternately, if the host has a user in any of the spaces specified
            # for access, then the host can see this room (and should do filtering
            # if the requester cannot see it).
            if await self._event_auth_handler.has_restricted_join_rules(
                state_ids, room_version
            ):
                (
                    allowed_rooms,
                    _,
                ) = await self._event_auth_handler.get_rooms_that_allow_join(state_ids)
                for space_id in allowed_rooms:
                    if await self._event_auth_handler.is_host_in_room(space_id, origin):
                        return True

        logger.info(
            "room %s is unpeekable and requester %s is not a member / not allowed to join, omitting from summary",
            room_id,
            requester or origin,
        )
        return False

    async def _is_local_room_accessible_from_summary(
        self,
        room_id: str,
        hierarchy_state: RoomHierarchyState,
        requester: str | None,
        origin: str | None = None,
    ) -> bool:
        """The cached-path equivalent of `_is_local_room_accessible` (same
        semantics, see its docstring): decides access from the cached
        authoritative join rule / history visibility plus per-user (or
        per-server) cached membership lookups, without fetching room state.
        """
        try:
            room_version = await self._store.get_room_version(room_id)
        except UnsupportedRoomVersionError:
            # If a room with an unsupported room version is encountered, ignore
            # it to avoid breaking the entire summary response.
            return False

        # Include the room if it has join rules of public or knock.
        join_rule = hierarchy_state.join_rule
        if (
            join_rule == JoinRules.PUBLIC
            or (room_version.knock_join_rule and join_rule == JoinRules.KNOCK)
            or (
                room_version.knock_restricted_join_rule
                and join_rule == JoinRules.KNOCK_RESTRICTED
            )
        ):
            return True

        # Include the room if it is peekable.
        if hierarchy_state.history_visibility == HistoryVisibility.WORLD_READABLE:
            return True

        # Otherwise we need to check information specific to the user or server.
        if requester:
            # If they're in the room (or invited) they can see info on it.
            if room_id in await self._store.get_rooms_for_user(requester):
                return True
            if await self._store.get_invite_for_local_user_in_room(requester, room_id):
                return True

            # Otherwise, check if they should be allowed access via membership in a space.
            if await self._event_auth_handler.has_restricted_join_rules(
                hierarchy_state.join_rules_state_ids, room_version
            ):
                (
                    allowed_rooms,
                    _,
                ) = await self._event_auth_handler.get_rooms_that_allow_join(
                    hierarchy_state.join_rules_state_ids
                )
                if await self._event_auth_handler.is_user_in_rooms(
                    allowed_rooms, requester
                ):
                    return True

        # If this is a request over federation, check if the host is in the room or
        # has a user who could join the room.
        elif origin:
            if await self._event_auth_handler.is_host_in_room(
                room_id, origin
            ) or await self._store.is_host_invited(room_id, origin):
                return True

            # Alternately, if the host has a user in any of the spaces specified
            # for access, then the host can see this room (and should do filtering
            # if the requester cannot see it).
            if await self._event_auth_handler.has_restricted_join_rules(
                hierarchy_state.join_rules_state_ids, room_version
            ):
                (
                    allowed_rooms,
                    _,
                ) = await self._event_auth_handler.get_rooms_that_allow_join(
                    hierarchy_state.join_rules_state_ids
                )
                for space_id in allowed_rooms:
                    if await self._event_auth_handler.is_host_in_room(space_id, origin):
                        return True

        logger.info(
            "room %s is unpeekable and requester %s is not a member / not allowed to join, omitting from summary",
            room_id,
            requester or origin,
        )
        return False

    async def _is_remote_room_accessible(
        self, requester: str | None, room_id: str, room: JsonDict
    ) -> bool:
        """
        Calculate whether the room received over federation should be shown to the requester.

        It should return true if:

        * The requester is joined or can join the room (per MSC3173).
        * The history visibility is set to world readable.

        Note that the local server is not in the requested room (which is why the
        remote call was made in the first place), but the user could have access
        due to an invite, etc.

        Args:
            requester: The user requesting the summary. If not passed only world
                readability is checked.
            room_id: The room ID returned over federation.
            room: The summary of the room returned over federation.

        Returns:
            True if the room is accessible to the requesting user.
        """
        # The API doesn't return the room version so assume that a
        # join rule of knock is valid.
        if (
            room.get("join_rule", JoinRules.PUBLIC)
            in (JoinRules.PUBLIC, JoinRules.KNOCK, JoinRules.KNOCK_RESTRICTED)
            or room.get("world_readable") is True
        ):
            return True
        elif not requester:
            return False

        # Check if the user is a member of any of the allowed rooms from the response.
        allowed_rooms = room.get("allowed_room_ids")
        if allowed_rooms and isinstance(allowed_rooms, list):
            if await self._event_auth_handler.is_user_in_rooms(
                allowed_rooms, requester
            ):
                return True

        # Finally, check locally if we can access the room. The user might
        # already be in the room (if it was a child room), or there might be a
        # pending invite, etc.
        return await self._is_local_room_accessible(room_id, requester)

    async def _build_room_entry(
        self, room_id: str, state_ids: StateMap[str] | None = None
    ) -> JsonDict:
        """
        Generate en entry summarising a single room.

        Args:
            room_id: The room ID to summarize.
            state_ids: A current-state map for the room which includes the join
                rules event, if already fetched by the caller.

        Returns:
            The JSON dictionary for the room.
        """
        stats = await self._store.get_room_with_stats(room_id)

        # currently this should be impossible because we call
        # _is_local_room_accessible on the room before we get here, so
        # there should always be an entry
        assert stats is not None, "unable to retrieve stats for %s" % (room_id,)

        entry: JsonDict = {
            "room_id": stats.room_id,
            "room_version": stats.version,
            "name": stats.name,
            "topic": stats.topic,
            "canonical_alias": stats.canonical_alias,
            "num_joined_members": stats.joined_members,
            "avatar_url": stats.avatar,
            "world_readable": (
                stats.history_visibility == HistoryVisibility.WORLD_READABLE
            ),
            "guest_can_join": stats.guest_access == "can_join",
            "room_type": stats.room_type,
            "encryption": stats.encryption,
        }

        # Include allowed_room_ids for rooms with restricted join rules so that
        # clients can determine which memberships grant access.
        # Only the join rules event is needed for both has_restricted_join_rules
        # and get_rooms_that_allow_join, so avoid fetching full state.
        if state_ids is not None:
            join_rules_state_ids = state_ids
        else:
            join_rules_state_ids = (
                await self._storage_controllers.state.get_current_state_ids(
                    room_id,
                    state_filter=StateFilter.from_types([(EventTypes.JoinRules, "")]),
                )
            )
        if join_event_id := join_rules_state_ids.get((EventTypes.JoinRules, ""), None):
            # To get the freshest data available, pull the state for the join_rules
            # directly. In the unlikely case it is None, it will still be filtered out
            # below.
            #
            # XXX: The current `/room_summary` spec (as of 2026-09-15) says that the
            #  room is assumed to be `public` when `join_rule` isn't present but this
            #  directly contradicts the scenarios where `join_rule` doesn't exist. For
            #  example, if there is no `m.room.join_rules` event in the room, there is
            #  no default and the the auth rules effectively make it so no one can join
            #  except the room creator. The other scenario is if `join_rule` isn't a
            #  string (not a valid `m.room.join_rules` event). See
            #  https://github.com/matrix-org/matrix-spec/issues/2444
            join_event = await self._store.get_event(join_event_id)
            join_rule_content = join_event.content.get(EventContentFields.JOIN_RULE)
            if isinstance(join_rule_content, str):
                entry["join_rule"] = join_rule_content

        try:
            room_version = await self._store.get_room_version(room_id)
        except UnsupportedRoomVersionError:
            room_version = None

        if room_version and await self._event_auth_handler.has_restricted_join_rules(
            join_rules_state_ids, room_version
        ):
            allowed_rooms, _ = await self._event_auth_handler.get_rooms_that_allow_join(
                join_rules_state_ids
            )
            if allowed_rooms:
                entry["allowed_room_ids"] = allowed_rooms

        # Filter out Nones – rather omit the field altogether
        room_entry = {k: v for k, v in entry.items() if v is not None}

        return room_entry

    async def _get_child_events(
        self, room_id: str, state_ids: StateMap[str] | None = None
    ) -> Iterable[EventBase]:
        """
        Get the child events for a given room.

        The returned results are sorted for stability.

        Args:
            room_id: The room id to get the children of.
            state_ids: A current-state map for the room which includes the
                m.space.child events, if already fetched by the caller.

        Returns:
            An iterable of sorted child events.
        """

        # look for child rooms/spaces. Filter to just the m.space.child events
        # rather than fetching the room's full current state.
        if state_ids is not None:
            current_state_ids = state_ids
        else:
            current_state_ids = (
                await self._storage_controllers.state.get_current_state_ids(
                    room_id,
                    state_filter=StateFilter.from_types(
                        [(EventTypes.SpaceChild, None)]
                    ),
                )
            )

        events = await self._store.get_events_as_list(
            [
                event_id
                for key, event_id in current_state_ids.items()
                if key[0] == EventTypes.SpaceChild
            ]
        )

        # filter out any events without a "via" (which implies it has been redacted),
        # and order to ensure we return stable results.
        return sorted(filter(_has_valid_via, events), key=_child_events_comparison_key)

    async def get_room_summary(
        self,
        requester: str | None,
        room_id: str,
        remote_room_hosts: list[str] | None = None,
    ) -> JsonDict:
        """
        Implementation of the room summary C-S API, see
        https://spec.matrix.org/v1.19/client-server-api/#get_matrixclientv1room_summaryroomidoralias

        Args:
            requester:  user id of the user making this request, will be None
                for unauthenticated requests

            room_id: room id to summarise.

            remote_room_hosts: a list of homeservers to try fetching data through
                if we don't know it ourselves

        Returns:
            summary dict to return
        """
        is_in_room = await self._store.is_host_joined(room_id, self._server_name)

        if is_in_room:
            room_entry = await self._summarize_local_room(
                requester,
                None,
                room_id,
                # Suggested-only doesn't matter since no children are requested.
                suggested_only=False,
                include_children=False,
            )

            if not room_entry:
                raise NotFoundError("Room not found or is not accessible")

            room_summary = room_entry.room

            # If there was a requester, add their membership.
            if requester:
                (
                    membership,
                    _,
                ) = await self._store.get_local_current_membership_for_user_in_room(
                    requester, room_id
                )

                room_summary["membership"] = membership or "leave"
        else:
            # Reuse the hierarchy query over federation
            if remote_room_hosts is None:
                raise SynapseError(400, "Missing via to query remote room")

            (
                room_entry,
                children_room_entries,
                inaccessible_children,
            ) = await self._summarize_remote_room_hierarchy(
                _RoomQueueEntry(room_id, remote_room_hosts),
                suggested_only=True,
            )

            # The results over federation might include rooms that we, as the
            # requesting server, are allowed to see, but the requesting user is
            # not permitted to see.
            #
            # Filter the returned results to only what is accessible to the user.
            if not room_entry or not await self._is_remote_room_accessible(
                requester, room_entry.room_id, room_entry.room
            ):
                raise NotFoundError("Room not found or is not accessible")

            room = dict(room_entry.room)

            # If there was a requester, add their membership.
            # We keep the membership in the local membership table unless the
            # room is purged even for remote rooms.
            if requester:
                (
                    membership,
                    _,
                ) = await self._store.get_local_current_membership_for_user_in_room(
                    requester, room_id
                )
                room["membership"] = membership or "leave"

            return room

        return room_summary


@attr.s(frozen=True, slots=True, auto_attribs=True)
class _RoomQueueEntry:
    # The room ID of this entry.
    room_id: str
    # The server to query if the room is not known locally.
    via: StrCollection
    # The minimum number of hops necessary to get to this room (compared to the
    # originally requested room).
    depth: int = 0
    # The room summary for this room returned via federation. This will only be
    # used if the room is not known locally (and is not a space).
    remote_room: JsonDict | None = None


@attr.s(frozen=True, slots=True, auto_attribs=True)
class _RoomEntry:
    room_id: str
    # The room summary for this room.
    room: JsonDict
    # An iterable of the sorted, stripped children events for children of this room.
    #
    # This may not include all children.
    children_state_events: Sequence[JsonMapping] = ()

    def as_json(self) -> JsonDict:
        """
        Returns a JSON dictionary suitable for the room hierarchy endpoint.

        It returns the room summary including the stripped m.space.child events
        as a sub-key.
        """
        result = dict(self.room)
        result["children_state"] = self.children_state_events
        return result


def _stripped_child_has_valid_via(e: JsonMapping) -> bool:
    """`_has_valid_via` for the stripped child dicts of a cached RoomHierarchyState."""
    via = e["content"].get("via")
    if not via or not isinstance(via, list):
        return False
    return all(isinstance(v, str) for v in via)


def _stripped_child_comparison_key(
    child: JsonMapping,
) -> tuple[bool, str | None, int, str]:
    """`_child_events_comparison_key` for the stripped child dicts of a cached
    RoomHierarchyState. Ties beyond origin_server_ts break on the child room id
    (the state key), per MSC2946.
    """
    order = child["content"].get("order")
    if not isinstance(order, str):
        order = None
    elif len(order) > 50 or _INVALID_ORDER_CHARS_RE.search(order):
        order = None

    return order is None, order, child["origin_server_ts"], child["state_key"]


def _has_valid_via(e: EventBase) -> bool:
    via = e.content.get("via")
    if not via or not isinstance(via, list):
        return False
    for v in via:
        if not isinstance(v, str):
            logger.debug("Ignoring edge event %s with invalid via entry", e.event_id)
            return False
    return True


def _is_suggested_child_event(edge_event: EventBase) -> bool:
    suggested = edge_event.content.get("suggested")
    if isinstance(suggested, bool) and suggested:
        return True
    logger.debug("Ignorning not-suggested child %s", edge_event.state_key)
    return False


# Order may only contain characters in the range of \x20 (space) to \x7E (~) inclusive.
_INVALID_ORDER_CHARS_RE = re.compile(r"[^\x20-\x7E]")


def _child_events_comparison_key(
    child: EventBase,
) -> tuple[bool, str | None, int, str]:
    """
    Generate a value for comparing two child events for ordering.

    The rules for ordering are:

    1. The 'order' key, if it is valid.
    2. The 'origin_server_ts' of the 'm.space.child' event.
    3. The child room ID (the event's state key).

    Args:
        child: The event for generating a comparison key.

    Returns:
        The comparison key as a tuple of:
            False if the ordering is valid.
            The 'order' field or None if it is not given or invalid.
            The 'origin_server_ts' field.
            The child room ID.
    """
    order = child.content.get("order")
    # If order is not a string or doesn't meet the requirements, ignore it.
    if not isinstance(order, str):
        order = None
    elif len(order) > 50 or _INVALID_ORDER_CHARS_RE.search(order):
        order = None

    # Items without an order come last.
    #
    # NB the final tie-break is the CHILD room id (the state key), not the room
    # the event lives in — that is the same for every child of a space, so it
    # never actually broke a tie.
    return order is None, order, child.origin_server_ts, child.state_key
