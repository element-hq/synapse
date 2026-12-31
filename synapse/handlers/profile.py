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
import random
from bisect import bisect_right
from typing import TYPE_CHECKING

from twisted.internet.defer import CancelledError

from synapse.api.constants import ProfileFields, ProfileUpdateAction
from synapse.api.errors import (
    AuthError,
    Codes,
    HttpResponseException,
    RequestSendFailed,
    StoreError,
    SynapseError,
)
from synapse.replication.http.profile import (
    ReplicationProfileDeleteField,
    ReplicationProfileSetField,
)
from synapse.storage.databases.main.media_repository import LocalMedia, RemoteMedia
from synapse.storage.databases.main.profile import ProfileUpdate
from synapse.storage.roommember import ProfileInfo
from synapse.types import (
    JsonDict,
    JsonMapping,
    JsonValue,
    Requester,
    ScheduledTask,
    StreamKeyType,
    TaskStatus,
    UserID,
    create_requester,
)
from synapse.util.caches.descriptors import cached
from synapse.util.duration import Duration
from synapse.util.stringutils import parse_and_validate_mxc_uri

if TYPE_CHECKING:
    from synapse.server import HomeServer

logger = logging.getLogger(__name__)

MAX_DISPLAYNAME_LEN = 256
MAX_AVATAR_URL_LEN = 1000
# Field name length is specced at 255 bytes.
MAX_CUSTOM_FIELD_LEN = 255
UPDATE_JOIN_STATES_ACTION_NAME = "update_join_states"
UPDATE_JOIN_STATES_LOCK_NAME = "update_join_states_lock"
MSC4426_FIELDS = (
    "m.status",
    "m.call",
    "org.matrix.msc4426.status",
    "org.matrix.msc4426.call",
)


class ProfileHandler:
    """Handles fetching and updating user profile information.

    ProfileHandler can be instantiated directly on workers and will
    delegate to master when necessary.
    """

    def __init__(self, hs: "HomeServer"):
        self.server_name = hs.hostname  # nb must be called this for @cached
        self.clock = hs.get_clock()  # nb must be called this for @cached
        self.store = hs.get_datastores().main
        self.hs = hs
        self._notifier = hs.get_notifier()

        self.federation = hs.get_federation_client()
        hs.get_federation_registry().register_query_handler(
            "profile", self.on_profile_query
        )

        # We only need to poke the federation sender explicitly if it's on the
        # same instance. Other federation sender instances will get notified by
        # `synapse.app.generic_worker.FederationSenderHandler` when it sees it
        # in the profile updates stream.
        self.federation_sender = None
        if hs.should_send_federation():
            self.federation_sender = hs.get_federation_sender()

        self.user_directory_handler = hs.get_user_directory_handler()
        self.request_ratelimiter = hs.get_request_ratelimiter()

        self.max_avatar_size: int | None = hs.config.server.max_avatar_size
        self.allowed_avatar_mimetypes: list[str] | None = (
            hs.config.server.allowed_avatar_mimetypes
        )

        self._is_mine_server_name = hs.is_mine_server_name

        self._third_party_rules = hs.get_module_api_callbacks().third_party_event_rules

        self._task_scheduler = hs.get_task_scheduler()
        self._task_scheduler.register_action(
            self._update_join_states_task, UPDATE_JOIN_STATES_ACTION_NAME
        )
        self._worker_locks = hs.get_worker_locks_handler()

        # Profile updates stream
        self._include_profile_updates_in_sync = (
            hs.config.server.include_profile_updates_in_sync
        )
        self._is_events_writer = (
            hs.get_instance_name() in hs.config.worker.writers.events
        )
        self._delete_profile_field_client = ReplicationProfileDeleteField.make_client(
            self.hs
        )
        self._set_profile_field_client = ReplicationProfileSetField.make_client(self.hs)
        self._profile_updates_writer_instance = self.hs.config.worker.writers.events[0]

    async def get_locally_known_profiles(
        self, *, user_ids: set[str], field_names: set[str] | None = None
    ) -> dict[str, dict[str, JsonValue | dict[str, JsonValue]]]:
        """
        Get locally known profiles as a dictionary.

        Similar to `get_profile`, but for several user IDs. Different to that
        function in that using this will not trigger a fetch from remote
        servers. This function will only return profile information on users
        that we already have locally.

        Basically, until https://github.com/matrix-org/matrix-spec-proposals/pull/4259
        is implemented, this means local profiles only.

        Args:
            user_ids: Set of user IDs to fetch profile information for.
            field_names: Optional set of field names to filter profile
                information on.

        Returns:
            A dictionary of JSON dictionaries.
        """
        return await self.store.get_profile_data_for_users(
            user_ids=user_ids,
            field_names=field_names,
        )

    async def get_profile(self, user_id: str, ignore_backoff: bool = True) -> JsonDict:
        """
        Get a user's profile as a JSON dictionary.

        Args:
            user_id: The user to fetch the profile of.
            ignore_backoff: True to ignore backoff when fetching over federation.

        Returns:
            A JSON dictionary. For local queries this will include the displayname and avatar_url
            fields, if set. For remote queries it may contain arbitrary information.
        """
        target_user = UserID.from_string(user_id)

        if self.hs.is_mine(target_user):
            profileinfo = await self.store.get_profileinfo(target_user)
            extra_fields = await self.store.get_profile_fields(target_user)

            if (
                profileinfo.display_name is None
                and profileinfo.avatar_url is None
                and not extra_fields
            ):
                raise SynapseError(404, "Profile was not found", Codes.NOT_FOUND)

            # Do not include display name or avatar if unset.
            ret = {}
            if profileinfo.display_name is not None:
                ret[ProfileFields.DISPLAYNAME] = profileinfo.display_name
            if profileinfo.avatar_url is not None:
                ret[ProfileFields.AVATAR_URL] = profileinfo.avatar_url
            if extra_fields:
                ret.update(extra_fields)

            return ret
        else:
            try:
                result = await self.federation.make_query(
                    destination=target_user.domain,
                    query_type="profile",
                    args={"user_id": user_id},
                    ignore_backoff=ignore_backoff,
                )

                # Strip out MSC4426 User Status fields as we currently don't have support
                # for federating these. Without this, clients will cache stale data
                # of user status fields they may receive through a federated profile
                # fetch. Until we start delivering profile fields for remote users in
                # the sync stream, like we do for local users, we should strip these
                # profile fields away to avoid confusing users.
                # TODO: remove when profile fields are pushed over federation and the
                # profile updates stream is adjusted to deliver remote profile fields.
                for key in MSC4426_FIELDS:
                    result.pop(key, None)
                return result
            except RequestSendFailed as e:
                raise SynapseError(502, "Failed to fetch profile") from e
            except HttpResponseException as e:
                if e.code < 500 and e.code not in (403, 404):
                    # Other codes are not allowed in c2s API
                    logger.info(
                        "Server replied with wrong response: %s %s", e.code, e.msg
                    )

                    raise SynapseError(502, "Failed to fetch profile")
                raise e.to_synapse_error()

    async def get_displayname(self, target_user: UserID) -> str | None:
        """
        Fetch a user's display name from their profile.

        Args:
            target_user: The user to fetch the display name of.

        Returns:
            The user's display name or None if unset.
        """
        if self.hs.is_mine(target_user):
            try:
                displayname = await self.store.get_profile_displayname(target_user)
            except StoreError as e:
                if e.code == 404:
                    raise SynapseError(404, "Profile was not found", Codes.NOT_FOUND)
                raise

            return displayname
        else:
            try:
                result = await self.federation.make_query(
                    destination=target_user.domain,
                    query_type="profile",
                    args={"user_id": target_user.to_string(), "field": "displayname"},
                    ignore_backoff=True,
                )
            except RequestSendFailed as e:
                raise SynapseError(502, "Failed to fetch profile") from e
            except HttpResponseException as e:
                raise e.to_synapse_error()

            return result.get("displayname")

    async def set_displayname(
        self,
        *,
        target_user: UserID,
        requester: Requester,
        new_displayname: str,
        by_admin: bool = False,
        propagate: bool = True,
    ) -> int | None:
        """Set the displayname of a user

        Preconditions:
        - This must NOT be called as part of deactivating the user, because we will
          notify modules about the change whilst claiming it is not related
          to user deactivation and we will also (if `propagate=True`) send
          updates into rooms, which could cause rooms to be accidentally joined
          after the deactivated user has left them.

          FIXME: This precondition seems to lack a test.

        Args:
            target_user: the user whose displayname is to be changed.
            requester: The user attempting to make this change.
            new_displayname: The displayname to give this user.
            by_admin: Whether this change was made by an administrator.
            propagate: Whether this change also applies to the user's membership events.

        Returns:
            Stream ID of the profile updates stream row that was just inserted.
        """
        if not self.hs.is_mine(target_user):
            raise SynapseError(400, "User is not hosted on this homeserver")

        if not by_admin and target_user != requester.user:
            raise AuthError(400, "Cannot set another user's displayname")

        if not by_admin and not self.hs.config.registration.enable_set_displayname:
            profile = await self.store.get_profileinfo(target_user)
            if profile.display_name:
                # The spec reserves 400 for malformed input; disabled profile
                # modifications are covered by the 403 response of
                # https://spec.matrix.org/v1.19/client-server-api/#put_matrixclientv3profileuseridkeyname
                raise SynapseError(
                    403,
                    "Changing display name is disabled on this server",
                    Codes.FORBIDDEN,
                )

        if not isinstance(new_displayname, str):
            raise SynapseError(
                400, "'displayname' must be a string", errcode=Codes.INVALID_PARAM
            )

        if len(new_displayname) > MAX_DISPLAYNAME_LEN:
            raise SynapseError(
                400, "Displayname is too long (max %i)" % (MAX_DISPLAYNAME_LEN,)
            )

        displayname_to_set: str | None = new_displayname.strip()
        if new_displayname == "":
            displayname_to_set = None

        # If the admin changes the display name of a user, the requesting user cannot send
        # the join event to update the display name in the rooms.
        # This must be done by the target user themselves.
        if by_admin:
            requester = create_requester(
                target_user,
                authenticated_entity=requester.authenticated_entity,
            )

        stream_id = await self.store.set_profile_field(
            target_user,
            ProfileFields.DISPLAYNAME,
            displayname_to_set,
        )

        profile = await self.store.get_profileinfo(target_user)

        await self.user_directory_handler.handle_local_profile_change(
            target_user.to_string(), profile
        )

        await self._third_party_rules.on_profile_update(
            target_user.to_string(), profile, by_admin, deactivation=False
        )

        if propagate:
            await self._update_join_states(requester, target_user)

        return stream_id

    async def get_avatar_url(self, target_user: UserID) -> str | None:
        """
        Fetch a user's avatar URL from their profile.

        Args:
            target_user: The user to fetch the avatar URL of.

        Returns:
            The user's avatar URL or None if unset.
        """
        if self.hs.is_mine(target_user):
            try:
                avatar_url = await self.store.get_profile_avatar_url(target_user)
            except StoreError as e:
                if e.code == 404:
                    raise SynapseError(404, "Profile was not found", Codes.NOT_FOUND)
                raise
            return avatar_url
        else:
            try:
                result = await self.federation.make_query(
                    destination=target_user.domain,
                    query_type="profile",
                    args={"user_id": target_user.to_string(), "field": "avatar_url"},
                    ignore_backoff=True,
                )
            except RequestSendFailed as e:
                raise SynapseError(502, "Failed to fetch profile") from e
            except HttpResponseException as e:
                raise e.to_synapse_error()

            return result.get("avatar_url")

    async def set_avatar_url(
        self,
        *,
        target_user: UserID,
        requester: Requester,
        new_avatar_url: str,
        by_admin: bool = False,
        propagate: bool = True,
    ) -> int | None:
        """Set a new avatar URL for a user.

        Preconditions:
        - This must NOT be called as part of deactivating the user, because we will
          notify modules about the change whilst claiming it is not related
          to user deactivation and we will also (if `propagate=True`) send
          updates into rooms, which could cause rooms to be accidentally joined
          after the deactivated user has left them.

          FIXME: This precondition seems to lack a test.

        Args:
            target_user: the user whose avatar URL is to be changed.
            requester: The user attempting to make this change.
            new_avatar_url: The avatar URL to give this user.
            by_admin: Whether this change was made by an administrator.
            propagate: Whether this change also applies to the user's membership events.

        Returns:
            Stream ID of the profile updates stream row that was just inserted.
        """
        if not self.hs.is_mine(target_user):
            raise SynapseError(400, "User is not hosted on this homeserver")

        if not by_admin and target_user != requester.user:
            raise AuthError(400, "Cannot set another user's avatar_url")

        if not by_admin and not self.hs.config.registration.enable_set_avatar_url:
            profile = await self.store.get_profileinfo(target_user)
            if profile.avatar_url:
                # The spec reserves 400 for malformed input; disabled profile
                # modifications are covered by the 403 response of
                # https://spec.matrix.org/v1.19/client-server-api/#put_matrixclientv3profileuseridkeyname
                raise SynapseError(
                    403, "Changing avatar is disabled on this server", Codes.FORBIDDEN
                )

        if not isinstance(new_avatar_url, str):
            raise SynapseError(
                400, "'avatar_url' must be a string", errcode=Codes.INVALID_PARAM
            )

        if len(new_avatar_url) > MAX_AVATAR_URL_LEN:
            raise SynapseError(
                400, "Avatar URL is too long (max %i)" % (MAX_AVATAR_URL_LEN,)
            )

        if not await self.check_avatar_size_and_mime_type(new_avatar_url):
            raise SynapseError(403, "This avatar is not allowed", Codes.FORBIDDEN)

        avatar_url_to_set: str | None = new_avatar_url
        if new_avatar_url == "":
            avatar_url_to_set = None

        # Same like set_displayname
        if by_admin:
            requester = create_requester(
                target_user, authenticated_entity=requester.authenticated_entity
            )

        stream_id = await self.store.set_profile_field(
            target_user,
            ProfileFields.AVATAR_URL,
            avatar_url_to_set,
        )

        profile = await self.store.get_profileinfo(target_user)

        await self.user_directory_handler.handle_local_profile_change(
            target_user.to_string(), profile
        )

        await self._third_party_rules.on_profile_update(
            target_user.to_string(), profile, by_admin, deactivation=False
        )

        if propagate:
            await self._update_join_states(requester, target_user)

        return stream_id

    async def delete_profile_upon_deactivation(
        self,
        target_user: UserID,
        requester: Requester,
        by_admin: bool = False,
    ) -> None:
        """
        Clear the user's profile upon user deactivation (specifically, when user erasure is needed).

        This includes the displayname, avatar_url, all custom profile fields.

        The user directory is NOT updated in any way; it is the caller's responsibility to remove
        the user from the user directory.

        Rooms' join states are NOT updated in any way; it is the caller's responsibility to soon
        **leave** the room on the user's behalf, so there's no point sending new join events into
        rooms to propagate the profile deletion.
        See the `users_pending_deactivation` table and the associated user parter loop.

        Profile update streams are NOT updated in any way; this happens when the
        event persister processes the room leave events triggered elsewhere as above.

        TODO due to MSC4259 including federation of profile fields, we might want
        to change the above assumption and include deleted fields due to deactivation?
        """
        if not self.hs.is_mine(target_user):
            raise SynapseError(400, "User is not hosted on this homeserver")

        # Prevent users from deactivating anyone but themselves,
        # except for admins who can deactivate anyone.
        if not by_admin and target_user != requester.user:
            # It's a little strange to have this check here, but given all the sibling
            # methods have these checks, it'd be even stranger to be inconsistent and not
            # have it.
            raise AuthError(400, "Cannot remove another user's profile")

        # Record the profile delete
        await self.store.delete_profile(
            user_id=target_user,
        )

        await self._third_party_rules.on_profile_update(
            target_user.to_string(),
            ProfileInfo(None, None),
            by_admin,
            deactivation=True,
        )

    async def dispatch_set_profile_field(
        self,
        *,
        target_user: UserID,
        requester: Requester,
        field_name: str,
        new_value: JsonValue | dict[str, JsonValue],
        by_admin: bool = False,
        propagate: bool = True,
    ) -> None:
        """
        Dispatch setting a profile field value. This either happens in the same
        instance, if configured for profile updates, or via replication in the
        right instance.

        Args:
            target_user: the user whose profile field is to be changed.
            requester: The user attempting to make this change.
            field_name: The field name to update.
            new_value: New value for the profile field.
            by_admin: Whether this change was made by an administrator.
            propagate: Whether this change also applies to the user's membership events.
        """
        if self._is_events_writer:
            await self.set_field(
                target_user=target_user,
                requester=requester,
                field_name=field_name,
                new_value=new_value,
                by_admin=by_admin,
                propagate=propagate,
            )
        else:
            # Offload to the right worker via http replication
            await self._set_profile_field_client(
                instance_name=self._profile_updates_writer_instance,
                user_id=target_user.to_string(),
                requester=requester,
                field_name=field_name,
                new_value=new_value,
                by_admin=by_admin,
                propagate=propagate,
            )

    @cached()
    async def check_avatar_size_and_mime_type(self, mxc: str) -> bool:
        """Check that the size and content type of the avatar at the given MXC URI are
        within the configured limits.

        If the given `mxc` is empty, no checks are performed. (Users are always able to
        unset their avatar.)

        Args:
            mxc: The MXC URI at which the avatar can be found.

        Returns:
             A boolean indicating whether the file can be allowed to be set as an avatar.
        """
        if mxc == "":
            return True

        if not self.max_avatar_size and not self.allowed_avatar_mimetypes:
            return True

        host, port, media_id = parse_and_validate_mxc_uri(mxc)
        if port is not None:
            server_name = host + ":" + str(port)
        else:
            server_name = host

        if self._is_mine_server_name(server_name):
            media_info: (
                LocalMedia | RemoteMedia | None
            ) = await self.store.get_local_media(media_id)
        else:
            media_info = await self.store.get_cached_remote_media(server_name, media_id)

        if media_info is None:
            # Both configuration options need to access the file's metadata, and
            # retrieving remote avatars just for this becomes a bit of a faff, especially
            # if e.g. the file is too big. It's also generally safe to assume most files
            # used as avatar are uploaded locally, or if the upload didn't happen as part
            # of a PUT request on /avatar_url that the file was at least previewed by the
            # user locally (and therefore downloaded to the remote media cache).
            logger.warning("Forbidding avatar change to %s: avatar not on server", mxc)
            return False

        if self.max_avatar_size:
            if media_info.media_length is None:
                logger.warning(
                    "Forbidding avatar change to %s: unknown media size",
                    mxc,
                )
                return False
            # Ensure avatar does not exceed max allowed avatar size
            if media_info.media_length > self.max_avatar_size:
                logger.warning(
                    "Forbidding avatar change to %s: %d bytes is above the allowed size "
                    "limit",
                    mxc,
                    media_info.media_length,
                )
                return False

        if self.allowed_avatar_mimetypes:
            # Ensure the avatar's file type is allowed
            if (
                self.allowed_avatar_mimetypes
                and media_info.media_type not in self.allowed_avatar_mimetypes
            ):
                logger.warning(
                    "Forbidding avatar change to %s: mimetype %s not allowed",
                    mxc,
                    media_info.media_type,
                )
                return False

        return True

    async def get_profile_field(
        self, target_user: UserID, field_name: str
    ) -> JsonValue | dict[str, JsonValue]:
        """
        Fetch a user's profile from the database for local users and over federation
        for remote users.

        Args:
            target_user: The user ID to fetch the profile for.
            field_name: The field to fetch the profile for.

        Returns:
            The value for the profile field or None if the field does not exist.
        """
        if self.hs.is_mine(target_user):
            try:
                field_value = await self.store.get_profile_field(
                    target_user, field_name
                )
            except StoreError as e:
                if e.code == 404:
                    raise SynapseError(404, "Profile was not found", Codes.NOT_FOUND)
                raise

            return field_value
        else:
            # Strip out MSC4426 User Status fields as we currently don't have support
            # for federating these. Without this, clients will cache stale data
            # of user status fields they may receive through a federated profile field
            # fetch. Until we start delivering profile fields for remote users in
            # the sync stream, like we do for local users, we should strip these
            # profile fields away to avoid confusing users.
            # TODO: remove when profile fields are pushed over federation and the
            # profile updates stream is adjusted to deliver remote profile fields.
            if field_name in MSC4426_FIELDS:
                raise SynapseError(404, "Profile was not found", Codes.NOT_FOUND)
            try:
                result = await self.federation.make_query(
                    destination=target_user.domain,
                    query_type="profile",
                    args={"user_id": target_user.to_string(), "field": field_name},
                    ignore_backoff=True,
                )
            except RequestSendFailed as e:
                raise SynapseError(502, "Failed to fetch profile") from e
            except HttpResponseException as e:
                raise e.to_synapse_error()

            return result.get(field_name)

    async def set_field(
        self,
        *,
        target_user: UserID,
        requester: Requester,
        field_name: str,
        new_value: JsonValue | dict[str, JsonValue],
        by_admin: bool = False,
        propagate: bool = True,
    ) -> None:
        """Wrapper function for setting any profile field for a user."""
        if field_name == ProfileFields.DISPLAYNAME:
            if not isinstance(new_value, str):
                raise SynapseError(
                    400, "'displayname' must be a string", errcode=Codes.INVALID_PARAM
                )
            stream_id = await self.set_displayname(
                target_user=target_user,
                requester=requester,
                new_displayname=new_value,
                by_admin=by_admin,
                propagate=propagate,
            )
        elif field_name == ProfileFields.AVATAR_URL:
            if not isinstance(new_value, str):
                raise SynapseError(
                    400, "'avatar_url' must be a string", errcode=Codes.INVALID_PARAM
                )
            stream_id = await self.set_avatar_url(
                target_user=target_user,
                requester=requester,
                new_avatar_url=new_value,
                by_admin=by_admin,
                propagate=propagate,
            )
        else:
            stream_id = await self.set_profile_field(
                target_user=target_user,
                requester=requester,
                field_name=field_name,
                new_value=new_value,
                by_admin=by_admin,
            )

        if stream_id is not None:
            room_ids = await self.store.get_rooms_for_user(target_user.to_string())
            if room_ids:
                # Wake up the stream for the rooms involved
                self._notifier.on_new_event(
                    StreamKeyType.PROFILE_UPDATES,
                    stream_id,
                    rooms=room_ids,
                )
            else:
                # Wake up the stream for ourselves, as we might be updating our
                # profile even if we don't have rooms
                self._notifier.on_new_event(
                    StreamKeyType.PROFILE_UPDATES,
                    stream_id,
                    users=[target_user],
                )

            await self._send_update_over_federation(target_user, field_name, stream_id)

    async def _send_update_over_federation(
        self, target_user: UserID, field_name: str, stream_id: int
    ) -> None:
        """Queue sending a profile field change to other servers, if we're the
        federation sender.

        If we're not the federation sender, the right instance will pick up this update
        via replication.

        Args:
            target_user: The user whose profile was changed.
            field_name: The name of the field that was set or removed.
            stream_id: The profile updates stream ID of the change.
        """
        if not self.federation_sender:
            return

        await self.federation_sender.send_profile_update(
            ProfileUpdate(
                stream_id=stream_id,
                user_id=target_user.to_string(),
                action=ProfileUpdateAction.UPDATE,
                affected_fields=frozenset([field_name]),
            )
        )

    async def set_profile_field(
        self,
        *,
        target_user: UserID,
        requester: Requester,
        field_name: str,
        new_value: JsonValue | dict[str, JsonValue],
        by_admin: bool = False,
    ) -> int | None:
        """Set a new profile field for a user.

        Preconditions:
        - This must NOT be called as part of deactivating the user, because we will
          notify modules about the change whilst claiming it is not related
          to user deactivation.

          FIXME: This precondition seems to lack a test.

        Args:
            target_user: the user whose profile is to be changed.
            requester: The user attempting to make this change.
            field_name: The name of the profile field to update.
            new_value: The new field value for this user.
            by_admin: Whether this change was made by an administrator.
        """
        if not self.hs.is_mine(target_user):
            raise SynapseError(400, "User is not hosted on this homeserver")

        if not by_admin and target_user != requester.user:
            raise AuthError(403, "Cannot set another user's profile")

        # Don't recreate a profile row for a user that does not exist at all;
        # deactivated (e.g. erased) users do exist, so are allowed through.
        if await self.store.get_user_by_id(target_user.to_string()) is None:
            raise SynapseError(404, "User not found", Codes.NOT_FOUND)

        stream_id = await self.store.set_profile_field(
            target_user,
            field_name,
            new_value,
        )

        # Custom fields do not propagate into the user directory *or* rooms.
        profile = await self.store.get_profileinfo(target_user)
        await self._third_party_rules.on_profile_update(
            target_user.to_string(), profile, by_admin, deactivation=False
        )

        return stream_id

    async def dispatch_delete_profile_field(
        self,
        *,
        target_user: UserID,
        requester: Requester,
        field_name: str,
        by_admin: bool = False,
    ) -> None:
        """
        Dispatch deleting a profile field value. This either happens in the same
        instance, if configured for profile updates, or via replication in the
        right instance.

        To delete a displayname / avatar_uri, use the `dispatch_set_profile_field`
        method, using an empty string as the value.

        Args:
            target_user: the user whose profile field is to be changed.
            requester: The user attempting to make this change.
            field_name: The field name to update.
            by_admin: Whether this change was made by an administrator.
        """
        assert field_name not in (ProfileFields.DISPLAYNAME, ProfileFields.AVATAR_URL)
        if self._is_events_writer:
            await self.delete_profile_field(
                target_user=target_user,
                requester=requester,
                field_name=field_name,
                by_admin=by_admin,
            )
        else:
            # Offload to the right worker via http replication
            await self._delete_profile_field_client(
                instance_name=self._profile_updates_writer_instance,
                user_id=target_user.to_string(),
                requester=requester,
                field_name=field_name,
                by_admin=by_admin,
            )

    async def delete_profile_field(
        self,
        target_user: UserID,
        requester: Requester,
        field_name: str,
        *,
        by_admin: bool = False,
    ) -> None:
        """Delete a field from a user's profile.

        This should only be called for custom profile fields,
        not displayname or avatar_url.

        Preconditions:
        - This must NOT be called as part of deactivating the user, because we will
          notify modules about the change whilst claiming it is not related
          to user deactivation.

          FIXME: This precondition seems to lack a test.

        Args:
            target_user: the user whose profile is to be changed.
            requester: The user attempting to make this change.
            field_name: The name of the profile field to remove.
            by_admin: Whether this change was made by an administrator.
        """
        assert field_name not in (ProfileFields.DISPLAYNAME, ProfileFields.AVATAR_URL)

        if not self.hs.is_mine(target_user):
            raise SynapseError(400, "User is not hosted on this homeserver")

        if not by_admin and target_user != requester.user:
            raise AuthError(400, "Cannot set another user's profile")

        stream_id = await self.store.delete_profile_field(
            target_user,
            field_name,
        )

        # Custom fields do not propagate into the user directory *or* rooms.
        profile = await self.store.get_profileinfo(target_user)
        await self._third_party_rules.on_profile_update(
            target_user.to_string(), profile, by_admin, deactivation=False
        )

        if stream_id:
            room_ids = await self.store.get_rooms_for_user(target_user.to_string())
            if room_ids:
                # Wake up the stream for the rooms involved
                self._notifier.on_new_event(
                    StreamKeyType.PROFILE_UPDATES,
                    stream_id,
                    rooms=room_ids,
                )
            else:
                # Wake up the stream for ourselves, as we might be updating our
                # profile even if we don't have rooms
                self._notifier.on_new_event(
                    StreamKeyType.PROFILE_UPDATES,
                    stream_id,
                    users=[target_user],
                )

            await self._send_update_over_federation(target_user, field_name, stream_id)

    async def on_profile_query(self, args: JsonDict) -> JsonDict:
        """Handles federation profile query requests."""

        if not self.hs.config.federation.allow_profile_lookup_over_federation:
            raise SynapseError(
                403,
                "Profile lookup over federation is disabled on this homeserver",
                Codes.FORBIDDEN,
            )

        user = UserID.from_string(args["user_id"])
        if not self.hs.is_mine(user):
            raise SynapseError(400, "User is not hosted on this homeserver")

        just_field = args.get("field", None)

        response: JsonDict = {}
        try:
            if just_field is None or just_field == ProfileFields.DISPLAYNAME:
                displayname = await self.store.get_profile_displayname(user)
                # do not set the displayname field if it is None,
                # since then we send a null in the JSON response
                if displayname is not None:
                    response["displayname"] = displayname
            if just_field is None or just_field == ProfileFields.AVATAR_URL:
                avatar_url = await self.store.get_profile_avatar_url(user)
                # do not set the avatar_url field if it is None,
                # since then we send a null in the JSON response
                if avatar_url is not None:
                    response["avatar_url"] = avatar_url

            if just_field is None:
                response.update(await self.store.get_profile_fields(user))
            elif just_field not in (
                ProfileFields.DISPLAYNAME,
                ProfileFields.AVATAR_URL,
            ):
                response[just_field] = await self.store.get_profile_field(
                    user, just_field
                )
        except StoreError as e:
            if e.code == 404:
                raise SynapseError(404, "Profile was not found", Codes.NOT_FOUND)
            raise

        return response

    async def _update_join_states(
        self, requester: Requester, target_user: UserID
    ) -> None:
        """
        Update the membership events of each room the user is joined to with the
        new profile information.

        Note that this stomps over any custom display name or avatar URL in member events.
        """
        if not self.hs.is_mine(target_user):
            return

        await self.request_ratelimiter.ratelimit(requester)

        # Do not actually update the room state for shadow-banned users.
        if requester.shadow_banned:
            # We randomly sleep a bit just to annoy the requester.
            await self.clock.sleep(Duration(seconds=random.randint(1, 10)))
            return

        target_user_str = target_user.to_string()

        # Cancel any ongoing profile membership updates for this user,
        # and start a new one.
        async with self._worker_locks.acquire_lock(
            UPDATE_JOIN_STATES_LOCK_NAME,
            target_user_str,
        ):
            tasks_to_cancel = await self._task_scheduler.get_tasks(
                actions=[UPDATE_JOIN_STATES_ACTION_NAME],
                resource_id=target_user_str,
                statuses=[TaskStatus.ACTIVE, TaskStatus.SCHEDULED],
            )
            assert len(tasks_to_cancel) <= 1, "Expected at most one task to cancel"
            for task in tasks_to_cancel:
                await self._task_scheduler.cancel_task(task.id)

            await self._task_scheduler.schedule_task(
                UPDATE_JOIN_STATES_ACTION_NAME,
                resource_id=target_user_str,
                params={
                    "requester_authenticated_entity": requester.authenticated_entity,
                },
            )

    async def _update_join_states_task(
        self,
        task: ScheduledTask,
    ) -> tuple[TaskStatus, JsonMapping | None, str | None]:
        assert task.resource_id
        assert task.params

        target_user = UserID.from_string(task.resource_id)
        room_ids = sorted(await self.store.get_rooms_for_user(target_user.to_string()))

        last_room_id = task.result.get("last_room_id", None) if task.result else None

        if last_room_id:
            # Filter out room IDs that have already been handled
            # by finding the first room ID greater than the last handled room ID
            # and slicing the list from that point onwards.
            room_ids = room_ids[bisect_right(room_ids, last_room_id) :]

        requester = create_requester(
            user_id=target_user,
            authenticated_entity=task.params.get("requester_authenticated_entity"),
        )

        for room_id in room_ids:
            handler = self.hs.get_room_member_handler()
            try:
                # Assume the target_user isn't a guest,
                # because we don't let guests set profile or avatar data.
                await handler.update_membership(
                    requester,
                    target_user,
                    room_id,
                    "join",  # We treat a profile update like a join.
                    ratelimit=False,  # Try to hide that these events aren't atomic.
                )
            except CancelledError as e:
                raise e
            except Exception as e:
                logger.warning(
                    "Failed to update join event for room %s - %s", room_id, str(e)
                )
            await self._task_scheduler.update_task(
                task.id, result={"last_room_id": room_id}
            )

        return TaskStatus.COMPLETE, None, None

    async def check_profile_query_allowed(
        self, target_user: UserID, requester: UserID | None = None
    ) -> None:
        """Checks whether a profile query is allowed. If the
        'limit_profile_requests_to_users_who_share_rooms' config flag is set to
        True and a 'requester' is provided, the query is only allowed if the two
        users share a room.

        Args:
            target_user: The owner of the queried profile.
            requester: The user querying for the profile.

        Raises:
            SynapseError(403): The two users share no room, or ne user couldn't
                be found to be in any room the server is in, and therefore the query
                is denied.
        """

        # Implementation of MSC1301: don't allow looking up profiles if the
        # requester isn't in the same room as the target. We expect requester to
        # be None when this function is called outside of a profile query, e.g.
        # when building a membership event. In this case, we must allow the
        # lookup.
        if (
            not self.hs.config.server.limit_profile_requests_to_users_who_share_rooms
            or not requester
        ):
            return

        # Always allow the user to query their own profile.
        if target_user.to_string() == requester.to_string():
            return

        try:
            requester_rooms = await self.store.get_rooms_for_user(requester.to_string())
            target_user_rooms = await self.store.get_rooms_for_user(
                target_user.to_string()
            )

            # Check if the room lists have no elements in common.
            if requester_rooms.isdisjoint(target_user_rooms):
                raise SynapseError(403, "Profile isn't available", Codes.FORBIDDEN)
        except StoreError as e:
            if e.code == 404:
                # This likely means that one of the users doesn't exist,
                # so we act as if we couldn't find the profile.
                raise SynapseError(403, "Profile isn't available", Codes.FORBIDDEN)
            raise

    async def check_profile_query_allowed_for_users(
        self,
        target_users: set[str],
        requester: UserID,
    ) -> set[str]:
        """Checks whether a profile query is allowed for a list of users. If the
        'limit_profile_requests_to_users_who_share_rooms' config flag is set to
        True, the query is only allowed if the two users share a room.

        Returns a list of users that this requester is allowed to query, dropping
        any from the passed in list that cannot be queried.

        Args:
            target_users: The owners of the queried profiles.
            requester: The user querying for the profile.
        """
        if not target_users:
            return set()

        if not self.hs.config.server.limit_profile_requests_to_users_who_share_rooms:
            return target_users

        requester_id = requester.to_string()
        other_user_ids = target_users - {requester_id}

        allowed = await self.store.do_users_share_a_room(
            user_id=requester_id,
            other_user_ids=list(other_user_ids),
        )
        if requester_id in target_users:
            # Always allow the user to query their own profile
            allowed.add(requester_id)
        return allowed
