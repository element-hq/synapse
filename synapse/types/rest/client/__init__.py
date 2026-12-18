#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright 2022 The Matrix.org Foundation C.I.C.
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
from typing import Collection, Final, TypeVar

import pydantic_core.core_schema
from pydantic import (
    ConfigDict,
    Field,
    GetPydanticSchema,
    PrivateAttr,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)
from typing_extensions import Annotated, Self

from synapse.api.constants import EventTypes, PresenceState, SlidingSync, StickyEvent
from synapse.types import (
    Absent,
    AbsentType,
    PositiveStrictInt,
    RoomID,
    UserID,
)
from synapse.types.rest import RequestBodyModel
from synapse.util.threepids import validate_email

T = TypeVar("T")

OpaqueIdentifierStr = Annotated[
    StrictStr,
    StringConstraints(
        pattern=r"^[0-9A-Za-z\-._~]+$",
        min_length=1,
        max_length=255,
    ),
]
"""
The opaque identifier grammar from the Matrix spec:

https://spec.matrix.org/v1.17/appendices/#opaque-identifiers
> - Identifiers must be entirely composed of the characters [0-9], [A-Z], [a-z], -, ., _, and ~.
> - Unless otherwise specified, identifiers must be at least one character and at most 255 characters in length
"""


def _none_to_absent(value: T | None) -> T | AbsentType:
    """Map a `None` (from a legacy request body) onto `Absent`."""
    return Absent if value is None else value


class AuthenticationData(RequestBodyModel):
    """
    Data used during user-interactive authentication.

    (The name "Authentication Data" is taken directly from the spec.)

    Additional keys will be present, depending on the `type` field. Use
    `.dict(exclude_unset=True)` to access them.
    """

    model_config = ConfigDict(extra="allow")

    session: StrictStr | None = None
    type: StrictStr | None = None


class UserInteractiveAuthBody(RequestBodyModel):
    """
    A request body that may carry user-interactive authentication data. Other keys
    are endpoint-specific and are left for the endpoint to handle.
    """

    model_config = ConfigDict(extra="allow")

    auth: AuthenticationData | None = None


# See also assert_valid_client_secret()
ClientSecretStr = Annotated[
    str,
    StringConstraints(
        pattern="^[0-9a-zA-Z.=_-]+$",
        min_length=1,
        max_length=255,
        strict=True,
    ),
]


class ThreepidRequestTokenBody(RequestBodyModel):
    client_secret: ClientSecretStr
    id_server: StrictStr | None = None
    id_access_token: StrictStr | None = None
    next_link: StrictStr | None = None
    send_attempt: StrictInt

    @model_validator(mode="after")
    def token_required_for_identity_server(self) -> Self:
        if self.id_server is not None and self.id_access_token is None:
            raise ValueError("id_access_token is required if an id_server is supplied.")
        return self


class EmailRequestTokenBody(ThreepidRequestTokenBody):
    email: StrictStr

    # Canonicalise the email address. The addresses are all stored canonicalised
    # in the database. This allows the user to reset his password without having to
    # know the exact spelling (eg. upper and lower case) of address in the database.
    # Without this, an email stored in the database as "foo@bar.com" would cause
    # user requests for "FOO@bar.com" to raise a Not Found error.
    #
    # A ValueError produces a Pydantic error of type "value_error", which
    # validate_json_object translates to M_INVALID_PARAM, the errcode the spec
    # lists for an invalid address on /account/3pid/email/requestToken:
    # https://spec.matrix.org/v1.19/client-server-api/#post_matrixclientv3account3pidemailrequesttoken
    @field_validator("email")
    @classmethod
    def _email_validator(cls, email: StrictStr) -> StrictStr:
        return validate_email(email)


ISO3166_1_Alpha_2 = Annotated[
    str,
    GetPydanticSchema(
        lambda source, handler: pydantic_core.core_schema.custom_error_schema(
            pydantic_core.core_schema.str_schema(pattern="[A-Z]{2}", strict=True),
            custom_error_type="value_error",
            custom_error_context={
                "error": "Not a valid ISO 3166-1 alpha-2 country code"
            },
        )
    ),
]


class MsisdnRequestTokenBody(ThreepidRequestTokenBody):
    country: ISO3166_1_Alpha_2
    phone_number: StrictStr


class StateValues:
    """
    Understood values of the (type, state_key) tuple in `required_state`.

    Old-draft MSC4186 only: will be removed after https://github.com/element-hq/synapse/issues/20605
    """

    # Include all state events of the given type
    WILDCARD: Final = "*"
    # Lazy-load room membership events (include room membership events for any event
    # `sender` or membership change target in the timeline). We only give special
    # meaning to this value when it's a `state_key`.
    LAZY: Final = "$LAZY"
    # Subsitute with the requester's user ID. Typically used by clients to get
    # the user's membership.
    ME: Final = "$ME"


class SlidingSyncBody(RequestBodyModel):
    """
    Sliding Sync API request body.

    Attributes:
        conn_id: An optional string to identify this connection to the server.
            Only one sliding sync connection is allowed per given conn_id (empty
            or not).
        lists: Sliding window API. A map of list key to list information
            (:class:`SlidingSyncList`). Max lists: 100. The list keys are opaque
            identifiers which the client is using to refer to the list.
        room_subscriptions: Room subscription API. A map of room ID to room subscription
            information. Used to subscribe to a specific room. Sometimes clients know
            exactly which room they want to get information about e.g by following a
            permalink or by refreshing a webapp currently viewing a specific room. The
            sliding window API alone is insufficient for this use case because there's
            no way to say "please track this room explicitly".
            Maximum number of subscriptions: 100.
        extensions: Extensions API. A map of extension key to extension config.
    """

    class CommonRoomParameters(RequestBodyModel):
        """
        Common parameters shared between the sliding window and room subscription APIs.

        Attributes:
            required_state: Required state for each room returned.
            timeline_limit: The maximum number of timeline events to return per response.
                (Max 1000 messages)
        """

        class RequiredStateRequest(RequestBodyModel):
            """
            `RequiredStateRequest` from v4 Sync
            """

            class Element(RequestBodyModel):
                """
                `RequiredStateElement` from v4 Sync
                """

                type: str | AbsentType = Absent
                """
                The event type to match. If omitted then matches all types.
                """

                state_key: str | AbsentType = Absent
                """
                The event state key to match. If omitted then matches all state keys.

                Note: it is possible to match a specific state key, for all event types, by specifying `state_key` but leaving `type` unset.
                """

            include: list[Element] = []
            """
            The set of state to return (unless filtered out by `exclude`), if any.
            """

            exclude: list[Element] = []
            """
            The set of state to filter out before returning, if any.
            """

            lazy_members: bool = False
            """
            Whether to enable lazy loaded membership behaviour. Defaults to `false`.
            """

            @staticmethod
            def from_legacy_pairs(
                required_state: Collection[tuple[str, str]], requester_user_id: UserID
            ) -> "SlidingSyncBody.CommonRoomParameters.RequiredStateRequest":
                """
                Convert from legacy-style (old-draft MSC4186) `required_state` pairs.

                Each item is a pair of `(event_type, state_key)`, with the `$LAZY`, `$ME` and `*` (wildcard)
                special markers being accepted.
                """

                lazy_members = False

                if (StateValues.WILDCARD, StateValues.WILDCARD) in required_state:
                    # As per old-draft MSC4186:
                    # > There is a special case when ["*", "*"] is used with additional entries:
                    # > the additional entries are FILTERED OUT the of the returned set of state events.
                    # > These additional entries cannot use * themselves. For example, ["*", "*"], ["m.room.member", "@alice:example.com"]
                    # > will exclude every m.room.member event except for @alice:example.com, and include every other state event.
                    # > In addition, ["*", "*"], ["m.space.child", "*"] is an error, the m.space.child filter is not
                    # > required as it would have been returned anyway.
                    # >
                    # > Synapse doesn't currently support filtering out state, and simply returns all state.
                    #
                    # So we can continue to cheat and just make this ALL state
                    return SlidingSyncBody.CommonRoomParameters.RequiredStateRequest(
                        include=[
                            SlidingSyncBody.CommonRoomParameters.RequiredStateRequest.Element(
                                type=Absent,
                                state_key=Absent,
                            )
                        ],
                        lazy_members=lazy_members,
                    )

                include = []

                for event_type_or_special, state_key_or_special in required_state:
                    if state_key_or_special == StateValues.ME:
                        # Pre-transform $ME into the correct value
                        state_key_or_special = requester_user_id.to_string()

                    if (
                        event_type_or_special == EventTypes.Member
                        and state_key_or_special == StateValues.LAZY
                    ):
                        lazy_members = True

                    elif event_type_or_special == StateValues.WILDCARD:
                        include.append(
                            SlidingSyncBody.CommonRoomParameters.RequiredStateRequest.Element(
                                type=Absent,
                                state_key=state_key_or_special,
                            )
                        )

                    elif state_key_or_special == StateValues.WILDCARD:
                        include.append(
                            SlidingSyncBody.CommonRoomParameters.RequiredStateRequest.Element(
                                type=event_type_or_special,
                                state_key=Absent,
                            )
                        )

                    else:
                        include.append(
                            SlidingSyncBody.CommonRoomParameters.RequiredStateRequest.Element(
                                type=event_type_or_special,
                                state_key=state_key_or_special,
                            )
                        )

                return SlidingSyncBody.CommonRoomParameters.RequiredStateRequest(
                    include=include,
                    lazy_members=lazy_members,
                )

        required_state: RequiredStateRequest
        timeline_limit: Annotated[int, Field(ge=0, le=1000, strict=True)]

    class SlidingSyncList(CommonRoomParameters):
        """
        Attributes:
            range: Sliding window range. If this field is missing, no sliding window
                is used and all rooms are returned in this list. Integers are
                *inclusive*.
            required_state: Required state for each room returned. An array of event
                type and state key tuples. Elements in this array are ORd together to
                produce the final set of state events to return.

                One unique exception is when you request all state events via `["*",
                "*"]`. When used, all state events are returned by default, and
                additional entries FILTER OUT the returned set of state events. These
                additional entries cannot use `*` themselves. For example, `["*", "*"],
                ["m.room.member", "@alice:example.com"]` will *exclude* every
                `m.room.member` event *except* for `@alice:example.com`, and include
                every other state event. In addition, `["*", "*"], ["m.space.child",
                "*"]` is an error, the `m.space.child` filter is not required as it
                would have been returned anyway.

                Room members can be lazily-loaded by using the special `$LAZY` state key
                (`["m.room.member", "$LAZY"]`). Typically, when you view a room, you
                want to retrieve all state events except for m.room.member events which
                you want to lazily load. To get this behaviour, clients can send the
                following::

                    {
                        "required_state": [
                            // activate lazy loading
                            ["m.room.member", "$LAZY"],
                            // request all state events _except_ for m.room.member
                            events which are lazily loaded
                            ["*", "*"]
                        ]
                    }

            timeline_limit: The maximum number of timeline events to return per response.
            filters: Filters to apply to the list before sorting.
        """

        class Filters(RequestBodyModel):
            """
            All fields are applied with AND operators, hence if `is_dm: True` and
            `is_encrypted: True` then only Encrypted DM rooms will be returned. The
            absence of fields implies no filter on that criteria: it does NOT imply
            `False`. These fields may be expanded through use of extensions.

            Attributes:
                is_dm: Flag which only returns rooms present (or not) in the DM section
                    of account data. If unset, both DM rooms and non-DM rooms are returned.
                    If False, only non-DM rooms are returned. If True, only DM rooms are
                    returned.
                spaces: Filter the room based on the space they belong to according to
                    `m.space.child` state events. If multiple spaces are present, a room can
                    be part of any one of the listed spaces (OR'd). The server will inspect
                    the `m.space.child` state events for the JOINED space room IDs given.
                    Servers MUST NOT navigate subspaces. It is up to the client to give a
                    complete list of spaces to navigate. Only rooms directly mentioned as
                    `m.space.child` events in these spaces will be returned. Unknown spaces
                    or spaces the user is not joined to will be ignored.
                is_encrypted: Flag which only returns rooms which have an
                    `m.room.encryption` state event. If unset, both encrypted and
                    unencrypted rooms are returned. If `False`, only unencrypted rooms are
                    returned. If `True`, only encrypted rooms are returned.
                is_invited: Flag which only returns rooms the user is currently invited
                    to. If unset, both invited and joined rooms are returned. If `False`, no
                    invited rooms are returned. If `True`, only invited rooms are returned.
                room_types: If specified, only rooms where the `m.room.create` event has
                    a `type` matching one of the strings in this array will be returned. If
                    this field is unset, all rooms are returned regardless of type. This can
                    be used to get the initial set of spaces for an account. For rooms which
                    do not have a room type, use `null`/`None` to include them.
                not_room_types: Same as `room_types` but inverted. This can be used to
                    filter out spaces from the room list. If a type is in both `room_types`
                    and `not_room_types`, then `not_room_types` wins and they are not included
                    in the result.
                tags: Filter the room based on its room tags. If multiple tags are
                    present, a room can have any one of the listed tags (OR'd).
                not_tags: Filter the room based on its room tags. Takes priority over
                    `tags`. For example, a room with tags A and B with filters `tags: [A]`
                    `not_tags: [B]` would NOT be included because `not_tags` takes priority over
                    `tags`. This filter is useful if your rooms list does NOT include the
                    list of favourite rooms again.
            """

            is_dm: StrictBool | AbsentType = Absent
            spaces: list[StrictStr] | AbsentType = Absent
            is_encrypted: StrictBool | AbsentType = Absent
            is_invited: StrictBool | AbsentType = Absent
            room_types: list[StrictStr | None] | AbsentType = Absent
            not_room_types: list[StrictStr | None] | AbsentType = Absent
            tags: list[StrictStr] | AbsentType = Absent
            not_tags: list[StrictStr] | AbsentType = Absent

        range: (
            Annotated[
                tuple[
                    Annotated[int, Field(ge=0, strict=True)],
                    Annotated[int, Field(ge=0, strict=True)],
                ],
                Field(strict=False),
            ]
            | AbsentType
        ) = Absent
        """
        Only present in v4 Sync. Old-draft MSC4186 supported multiple ranges

        In handlers, use `ranges()` instead!
        """

        filters: Filters | AbsentType = Absent

        # Only set when converted from the legacy API, which allows multiple ranges.
        _legacy_ranges: list[tuple[int, int]] | AbsentType | None = PrivateAttr(
            default=None
        )
        """
        Compatibility shim, only set when converted from the legacy API.
        Private field (not usable through the API)
        """

        def ranges(self) -> list[tuple[int, int]] | AbsentType:
            """
            Compatibility shim: remove when old-draft MSC4186 support is dropped.
            (See https://github.com/element-hq/synapse/issues/20605)

            Returns the list of sliding window ranges.
            Needed because the legacy API allows multiple ranges but the stable API
            simplified this to only one range.
            """

            if self._legacy_ranges is not None:
                return self._legacy_ranges
            if self.range is Absent:
                return Absent
            return [self.range]

    class RoomSubscription(CommonRoomParameters):
        pass

    class Extensions(RequestBodyModel):
        """The extensions section of the request.

        Extensions MUST have an `enabled` flag which defaults to `false`. If a client
        sends an unknown extension name, the server MUST ignore it (or else backwards
        compatibility between clients and servers is broken when a newer client tries to
        communicate with an older server).
        """

        class ToDeviceExtension(RequestBodyModel):
            """The to-device extension (MSC3885)

            Attributes:
                enabled
                limit: Maximum number of to-device messages to return
                since: The `next_batch` from the previous sync response
            """

            enabled: StrictBool = False
            limit: PositiveStrictInt = 100
            since: StrictStr | AbsentType = Absent

            @field_validator("since")
            @classmethod
            def since_token_check(
                cls, value: StrictStr | AbsentType
            ) -> StrictStr | AbsentType:
                if value is Absent:
                    return value

                # `since` comes in as an opaque string token but we know that it's just
                # an integer representing the position in the device inbox stream. We
                # want to pre-validate it to make sure it works fine in downstream code.
                try:
                    int(value)
                except ValueError:
                    raise ValueError(
                        "'extensions.to_device.since' is invalid (should look like an int)"
                    )

                return value

        class E2eeExtension(RequestBodyModel):
            """The E2EE device extension (MSC3884)

            Attributes:
                enabled
            """

            enabled: StrictBool = False

        class AccountDataExtension(RequestBodyModel):
            """The Account Data extension (MSC4548, previously MSC3959)

            Attributes:
                enabled
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class ReceiptsExtension(RequestBodyModel):
            """The Receipts extension (MSC4551, previously MSC3960)

            Attributes:
                enabled
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class TypingExtension(RequestBodyModel):
            """The Typing Notification extension (MSC4508, previously MSC3961)

            Attributes:
                enabled
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class ThreadSubscriptionsExtension(RequestBodyModel):
            """The Thread Subscriptions extension (MSC4308)

            Attributes:
                enabled
                limit: maximum number of subscription changes to return (default 100)
            """

            enabled: StrictBool = False
            limit: PositiveStrictInt = 100

        class StickyEventsExtension(RequestBodyModel):
            """The Sticky Events extension (MSC4354 / MSC4480)

            Attributes:
                enabled
                limit: maximum number of sticky events to return per room. Defaults
                    to, and is capped at, `StickyEvent.MAX_EVENTS_PER_ROOM_IN_SLIDING_SYNC`.
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            limit: PositiveStrictInt = StickyEvent.MAX_EVENTS_PER_ROOM_IN_SLIDING_SYNC
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class ProfilesExtension(RequestBodyModel):
            """The Profile Updates extension (MSC4262)

            Attributes:
                enabled
                fields: List of fields to filter upon (optional)
            """

            enabled: StrictBool = False
            # Optionally filter on specific fields
            fields: list[StrictStr] | AbsentType = Absent

        to_device: ToDeviceExtension | AbsentType = Absent
        e2ee: E2eeExtension | AbsentType = Absent
        account_data: AccountDataExtension | AbsentType = Absent
        receipts: ReceiptsExtension | AbsentType = Absent
        typing: TypingExtension | AbsentType = Absent
        thread_subscriptions: ThreadSubscriptionsExtension | AbsentType = Field(
            Absent, alias="io.element.msc4308.thread_subscriptions"
        )
        sticky_events: StickyEventsExtension | AbsentType = Field(
            Absent, alias="org.matrix.msc4354.sticky_events"
        )
        profiles: ProfilesExtension | AbsentType = Field(
            Absent, alias="org.matrix.msc4262.profiles"
        )

    pos: StrictStr | AbsentType = Absent
    """
    Omitted if this is the first request of a connection (initial sync). Otherwise, the `pos` token from the previous call to `/sync`
    """

    timeout: StrictInt = 0
    """
    How long to wait for new events in milliseconds. If omitted (or set to 0) the response is always returned immediately, even if there are no changes. Ignored when no `pos` is set.
    """

    set_presence: StrictStr = PresenceState.ONLINE
    """
    Same as in `/v3/sync`, controls whether the client is automatically marked as online by polling this API.
    """

    # This defaulting to empty string is slightly out of spec (or rather: spec is ambiguous about
    # whether empty string and absent field should be distinguished),
    # but it's what Synapse has always done and it probably won't cause any problems.
    conn_id: StrictStr = ""
    lists: dict[OpaqueIdentifierStr, SlidingSyncList] = {}
    room_subscriptions: dict[StrictStr, RoomSubscription] = {}
    extensions: Extensions = Field(default_factory=Extensions)

    @field_validator("set_presence")
    @classmethod
    def set_presence_check(cls, value: StrictStr) -> StrictStr:
        if value not in (
            PresenceState.ONLINE,
            PresenceState.OFFLINE,
            PresenceState.UNAVAILABLE,
        ):
            raise ValueError(f"Unknown 'set_presence' value: {value!r}")
        return value

    @field_validator("lists")
    @classmethod
    def lists_length_check(
        cls, value: dict[str, SlidingSyncList]
    ) -> dict[str, SlidingSyncList]:
        if len(value) > 100:
            raise ValueError(f"Maximum number of lists exceeded: {len(value)} > 100")
        return value

    @field_validator("room_subscriptions")
    @classmethod
    def room_subscriptions_length_check(
        cls, value: dict[str, RoomSubscription]
    ) -> dict[str, RoomSubscription]:
        if len(value) > 100:
            raise ValueError(
                f"Maximum number of room subscriptions exceeded: {len(value)} > 100"
            )
        for room_id in value:
            if not RoomID.is_valid(room_id):
                raise ValueError(f"Room subscription key is not a room ID: {room_id!r}")
        return value


class LegacySlidingSyncBody(RequestBodyModel):
    """
    Legacy old-draft MSC4186 Sliding Sync API request body.
    (See documentation on LegacySlidingSyncRestServlet)

    Should be considered frozen; don't change the definition.
    To be removed in: https://github.com/element-hq/synapse/issues/20605

    Attributes:
        conn_id: An optional string to identify this connection to the server.
            Only one sliding sync connection is allowed per given conn_id (empty
            or not).
        lists: Sliding window API. A map of list key to list information
            (:class:`SlidingSyncList`). Max lists: 100. The list keys should be
            arbitrary strings which the client is using to refer to the list. Keep this
            small as it needs to be sent a lot. Max length: 64 bytes.
        room_subscriptions: Room subscription API. A map of room ID to room subscription
            information. Used to subscribe to a specific room. Sometimes clients know
            exactly which room they want to get information about e.g by following a
            permalink or by refreshing a webapp currently viewing a specific room. The
            sliding window API alone is insufficient for this use case because there's
            no way to say "please track this room explicitly".
        extensions: Extensions API. A map of extension key to extension config.
    """

    def convert(
        self, *, pos: str | AbsentType, timeout: int, requester_user_id: UserID
    ) -> SlidingSyncBody:
        # Use `model_construct` to skip validation: the legacy API shouldn't be
        # subject to constraints added to the v4 API (e.g. the limit on the
        # number of room subscriptions).
        return SlidingSyncBody.model_construct(
            pos=pos,
            timeout=timeout,
            conn_id=self.conn_id or "",
            lists={
                list_key: sliding_sync_list.convert(requester_user_id)
                for list_key, sliding_sync_list in (self.lists or {}).items()
            },
            room_subscriptions={
                room_id: room_subscription.convert(requester_user_id)
                for room_id, room_subscription in (
                    self.room_subscriptions or {}
                ).items()
            },
            extensions=(
                self.extensions.convert()
                if self.extensions is not None
                else SlidingSyncBody.Extensions()
            ),
        )

    class CommonRoomParameters(RequestBodyModel):
        """
        Common parameters shared between the sliding window and room subscription APIs.

        Attributes:
            required_state: Required state for each room returned. An array of event
                type and state key tuples. Elements in this array are ORd together to
                produce the final set of state events to return. One unique exception is
                when you request all state events via `["*", "*"]`. When used, all state
                events are returned by default, and additional entries FILTER OUT the
                returned set of state events. These additional entries cannot use `*`
                themselves. For example, `["*", "*"], ["m.room.member",
                "@alice:example.com"]` will *exclude* every `m.room.member` event
                *except* for `@alice:example.com`, and include every other state event.
                In addition, `["*", "*"], ["m.space.child", "*"]` is an error, the
                `m.space.child` filter is not required as it would have been returned
                anyway.
            timeline_limit: The maximum number of timeline events to return per response.
                (Max 1000 messages)
        """

        required_state: list[
            Annotated[tuple[StrictStr, StrictStr], Field(strict=False)]
        ]
        timeline_limit: Annotated[int, Field(le=1000, strict=True)]

    class SlidingSyncList(CommonRoomParameters):
        """
        Attributes:
            ranges: Sliding window ranges. If this field is missing, no sliding window
                is used and all rooms are returned in this list. Integers are
                *inclusive*.
            slow_get_all_rooms: Just get all rooms (for clients that don't want to deal with
                sliding windows). When true, the `ranges` field is ignored.
            required_state: Required state for each room returned. An array of event
                type and state key tuples. Elements in this array are ORd together to
                produce the final set of state events to return.

                One unique exception is when you request all state events via `["*",
                "*"]`. When used, all state events are returned by default, and
                additional entries FILTER OUT the returned set of state events. These
                additional entries cannot use `*` themselves. For example, `["*", "*"],
                ["m.room.member", "@alice:example.com"]` will *exclude* every
                `m.room.member` event *except* for `@alice:example.com`, and include
                every other state event. In addition, `["*", "*"], ["m.space.child",
                "*"]` is an error, the `m.space.child` filter is not required as it
                would have been returned anyway.

                Room members can be lazily-loaded by using the special `$LAZY` state key
                (`["m.room.member", "$LAZY"]`). Typically, when you view a room, you
                want to retrieve all state events except for m.room.member events which
                you want to lazily load. To get this behaviour, clients can send the
                following::

                    {
                        "required_state": [
                            // activate lazy loading
                            ["m.room.member", "$LAZY"],
                            // request all state events _except_ for m.room.member
                            events which are lazily loaded
                            ["*", "*"]
                        ]
                    }

            timeline_limit: The maximum number of timeline events to return per response.
            filters: Filters to apply to the list before sorting.
        """

        def convert(self, requester_user_id: UserID) -> SlidingSyncBody.SlidingSyncList:
            converted = SlidingSyncBody.SlidingSyncList.model_construct(
                required_state=SlidingSyncBody.SlidingSyncList.RequiredStateRequest.from_legacy_pairs(
                    self.required_state, requester_user_id
                ),
                timeline_limit=self.timeline_limit,
                filters=(
                    self.filters.convert() if self.filters is not None else Absent
                ),
            )
            converted._legacy_ranges = _none_to_absent(self.ranges)
            return converted

        class Filters(RequestBodyModel):
            """
            All fields are applied with AND operators, hence if `is_dm: True` and
            `is_encrypted: True` then only Encrypted DM rooms will be returned. The
            absence of fields implies no filter on that criteria: it does NOT imply
            `False`. These fields may be expanded through use of extensions.

            Attributes:
                is_dm: Flag which only returns rooms present (or not) in the DM section
                    of account data. If unset, both DM rooms and non-DM rooms are returned.
                    If False, only non-DM rooms are returned. If True, only DM rooms are
                    returned.
                spaces: Filter the room based on the space they belong to according to
                    `m.space.child` state events. If multiple spaces are present, a room can
                    be part of any one of the listed spaces (OR'd). The server will inspect
                    the `m.space.child` state events for the JOINED space room IDs given.
                    Servers MUST NOT navigate subspaces. It is up to the client to give a
                    complete list of spaces to navigate. Only rooms directly mentioned as
                    `m.space.child` events in these spaces will be returned. Unknown spaces
                    or spaces the user is not joined to will be ignored.
                is_encrypted: Flag which only returns rooms which have an
                    `m.room.encryption` state event. If unset, both encrypted and
                    unencrypted rooms are returned. If `False`, only unencrypted rooms are
                    returned. If `True`, only encrypted rooms are returned.
                is_invite: Flag which only returns rooms the user is currently invited
                    to. If unset, both invited and joined rooms are returned. If `False`, no
                    invited rooms are returned. If `True`, only invited rooms are returned.
                room_types: If specified, only rooms where the `m.room.create` event has
                    a `type` matching one of the strings in this array will be returned. If
                    this field is unset, all rooms are returned regardless of type. This can
                    be used to get the initial set of spaces for an account. For rooms which
                    do not have a room type, use `null`/`None` to include them.
                not_room_types: Same as `room_types` but inverted. This can be used to
                    filter out spaces from the room list. If a type is in both `room_types`
                    and `not_room_types`, then `not_room_types` wins and they are not included
                    in the result.
                room_name_like: Synapse never implemented this filter.
                    It is ignored.
                tags: Filter the room based on its room tags. If multiple tags are
                    present, a room can have any one of the listed tags (OR'd).
                not_tags: Filter the room based on its room tags. Takes priority over
                    `tags`. For example, a room with tags A and B with filters `tags: [A]`
                    `not_tags: [B]` would NOT be included because `not_tags` takes priority over
                    `tags`. This filter is useful if your rooms list does NOT include the
                    list of favourite rooms again.
            """

            def convert(self) -> SlidingSyncBody.SlidingSyncList.Filters:
                return SlidingSyncBody.SlidingSyncList.Filters.model_construct(
                    is_dm=_none_to_absent(self.is_dm),
                    spaces=_none_to_absent(self.spaces),
                    is_encrypted=_none_to_absent(self.is_encrypted),
                    is_invited=_none_to_absent(self.is_invite),
                    room_types=_none_to_absent(self.room_types),
                    not_room_types=_none_to_absent(self.not_room_types),
                    tags=_none_to_absent(self.tags),
                    not_tags=_none_to_absent(self.not_tags),
                )

            is_dm: StrictBool | None = None
            spaces: list[StrictStr] | None = None
            is_encrypted: StrictBool | None = None
            is_invite: StrictBool | None = None
            room_types: list[StrictStr | None] | None = None
            not_room_types: list[StrictStr | None] | None = None
            room_name_like: StrictStr | None = None
            tags: list[StrictStr] | None = None
            not_tags: list[StrictStr] | None = None

        ranges: (
            list[
                Annotated[
                    tuple[
                        Annotated[int, Field(ge=0, strict=True)],
                        Annotated[int, Field(ge=0, strict=True)],
                    ],
                    Field(strict=False),
                ]
            ]
            | None
        ) = None
        slow_get_all_rooms: StrictBool | None = False
        filters: Filters | None = None

    class RoomSubscription(CommonRoomParameters):
        def convert(
            self, requester_user_id: UserID
        ) -> SlidingSyncBody.RoomSubscription:
            return SlidingSyncBody.RoomSubscription.model_construct(
                required_state=SlidingSyncBody.SlidingSyncList.RequiredStateRequest.from_legacy_pairs(
                    self.required_state, requester_user_id
                ),
                timeline_limit=self.timeline_limit,
            )

    class Extensions(RequestBodyModel):
        """The extensions section of the request.

        Extensions MUST have an `enabled` flag which defaults to `false`. If a client
        sends an unknown extension name, the server MUST ignore it (or else backwards
        compatibility between clients and servers is broken when a newer client tries to
        communicate with an older server).
        """

        def convert(self) -> SlidingSyncBody.Extensions:
            return SlidingSyncBody.Extensions.model_construct(
                to_device=(
                    SlidingSyncBody.Extensions.ToDeviceExtension.model_construct(
                        enabled=bool(self.to_device.enabled),
                        limit=self.to_device.limit,
                        since=_none_to_absent(self.to_device.since),
                    )
                    if self.to_device is not None
                    else Absent
                ),
                e2ee=(
                    SlidingSyncBody.Extensions.E2eeExtension.model_construct(
                        enabled=self.e2ee.enabled,
                    )
                    if self.e2ee is not None
                    else Absent
                ),
                account_data=(
                    SlidingSyncBody.Extensions.AccountDataExtension.model_construct(
                        enabled=self.account_data.enabled,
                        lists=self.account_data.lists,
                        rooms=self.account_data.rooms,
                    )
                    if self.account_data is not None
                    else Absent
                ),
                receipts=(
                    SlidingSyncBody.Extensions.ReceiptsExtension.model_construct(
                        enabled=self.receipts.enabled,
                        lists=self.receipts.lists,
                        rooms=self.receipts.rooms,
                    )
                    if self.receipts is not None
                    else Absent
                ),
                typing=(
                    SlidingSyncBody.Extensions.TypingExtension.model_construct(
                        enabled=self.typing.enabled,
                        lists=self.typing.lists,
                        rooms=self.typing.rooms,
                    )
                    if self.typing is not None
                    else Absent
                ),
                thread_subscriptions=(
                    SlidingSyncBody.Extensions.ThreadSubscriptionsExtension.model_construct(
                        enabled=self.thread_subscriptions.enabled,
                        limit=self.thread_subscriptions.limit,
                    )
                    if self.thread_subscriptions is not None
                    else Absent
                ),
                sticky_events=(
                    SlidingSyncBody.Extensions.StickyEventsExtension.model_construct(
                        enabled=self.sticky_events.enabled,
                        limit=self.sticky_events.limit,
                        lists=self.sticky_events.lists,
                        rooms=self.sticky_events.rooms,
                    )
                    if self.sticky_events is not Absent
                    else Absent
                ),
                profiles=(
                    SlidingSyncBody.Extensions.ProfilesExtension.model_construct(
                        enabled=self.profiles.enabled,
                        fields=self.profiles.fields,
                    )
                    if self.profiles is not Absent
                    else Absent
                ),
            )

        class ToDeviceExtension(RequestBodyModel):
            """The to-device extension (MSC3885)

            Attributes:
                enabled
                limit: Maximum number of to-device messages to return
                since: The `next_batch` from the previous sync response
            """

            enabled: StrictBool | None = False
            limit: PositiveStrictInt = 100
            since: StrictStr | None = None

            @field_validator("since")
            @classmethod
            def since_token_check(cls, value: StrictStr | None) -> StrictStr | None:
                # `since` comes in as an opaque string token but we know that it's just
                # an integer representing the position in the device inbox stream. We
                # want to pre-validate it to make sure it works fine in downstream code.
                if value is None:
                    return value

                try:
                    int(value)
                except ValueError:
                    raise ValueError(
                        "'extensions.to_device.since' is invalid (should look like an int)"
                    )

                return value

        class E2eeExtension(RequestBodyModel):
            """The E2EE device extension (MSC3884)

            Attributes:
                enabled
            """

            enabled: StrictBool = False

        class AccountDataExtension(RequestBodyModel):
            """The Account Data extension (MSC4548, previously MSC3959)

            Attributes:
                enabled
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class ReceiptsExtension(RequestBodyModel):
            """The Receipts extension (MSC4551, previously MSC3960)

            Attributes:
                enabled
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class TypingExtension(RequestBodyModel):
            """The Typing Notification extension (MSC4508, previously MSC3961)

            Attributes:
                enabled
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class ThreadSubscriptionsExtension(RequestBodyModel):
            """The Thread Subscriptions extension (MSC4308)

            Attributes:
                enabled
                limit: maximum number of subscription changes to return (default 100)
            """

            enabled: StrictBool = False
            limit: PositiveStrictInt = 100

        class StickyEventsExtension(RequestBodyModel):
            """The Sticky Events extension (MSC4354 / MSC4480)

            Attributes:
                enabled
                limit: maximum number of sticky events to return per room. Defaults
                    to, and is capped at, `StickyEvent.MAX_EVENTS_PER_ROOM_IN_SLIDING_SYNC`.
                lists: List of list keys (from the Sliding Window API) to apply this
                    extension to.
                rooms: List of room IDs (from the Room Subscription API) to apply this
                    extension to.
            """

            enabled: StrictBool = False
            limit: PositiveStrictInt = StickyEvent.MAX_EVENTS_PER_ROOM_IN_SLIDING_SYNC
            # Process all lists defined in the Sliding Window API. (This is the default.)
            lists: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]
            # Process all room subscriptions defined in the Room Subscription API. (This is the default.)
            rooms: list[StrictStr] = [SlidingSync.EXTENSION_WILDCARD]

        class ProfilesExtension(RequestBodyModel):
            """The Profile Updates extension (MSC4262)

            Attributes:
                enabled
                fields: List of fields to filter upon (optional)
            """

            enabled: StrictBool = False
            # Optionally filter on specific fields
            fields: list[StrictStr] | AbsentType = Absent

        to_device: ToDeviceExtension | None = None
        e2ee: E2eeExtension | None = None
        account_data: AccountDataExtension | None = None
        receipts: ReceiptsExtension | None = None
        typing: TypingExtension | None = None
        thread_subscriptions: ThreadSubscriptionsExtension | None = Field(
            None, alias="io.element.msc4308.thread_subscriptions"
        )
        sticky_events: StickyEventsExtension | AbsentType = Field(
            Absent, alias="org.matrix.msc4354.sticky_events"
        )
        profiles: ProfilesExtension | AbsentType = Field(
            Absent, alias="org.matrix.msc4262.profiles"
        )

    conn_id: StrictStr | None = None
    lists: (
        dict[
            Annotated[str, StringConstraints(max_length=64, strict=True)],
            SlidingSyncList,
        ]
        | None
    ) = None
    room_subscriptions: dict[StrictStr, RoomSubscription] | None = None
    extensions: Extensions | None = None

    @field_validator("lists")
    @classmethod
    def lists_length_check(
        cls, value: dict[str, SlidingSyncList] | None
    ) -> dict[str, SlidingSyncList] | None:
        if value is not None:
            assert len(value) <= 100, f"Max lists: 100 but saw {len(value)}"
        return value
