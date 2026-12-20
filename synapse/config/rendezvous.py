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

import logging
from typing import Any

from synapse.types import JsonDict

from ._base import Config, ConfigError

logger = logging.getLogger(__name__)

# The options from `experimental_features` which were used to configure the
# rendezvous API before MSC4388 was accepted, mapped to the stable option which
# replaces each of them.
DEPRECATED_EXPERIMENTAL_OPTIONS = {
    "msc4388_mode": "rendezvous.mode",
    "msc4388_session_ttl": "rendezvous.session_ttl",
    "msc4388_max_unauthenticated_sessions": "rendezvous.max_unauthenticated_sessions",
    "msc4388_rc_create": "rc_rendezvous_create",
    "msc4388_rc_requests": "rc_rendezvous_requests",
}


class RendezvousConfig(Config):
    """Configuration for the rendezvous API from MSC4388, which provides the
    secure channel used to sign in with a QR code."""

    section = "rendezvous"

    def read_config(self, config: JsonDict, **kwargs: Any) -> None:
        # Only an absent or empty section falls back to the defaults. Any other
        # non-dictionary value is rejected, rather than being ignored: someone
        # writing `rendezvous: false` expects it to disable the API, which
        # would otherwise be left enabled when MAS is.
        rendezvous = config.get("rendezvous")
        if rendezvous is None:
            rendezvous = {}
        if not isinstance(rendezvous, dict):
            raise ConfigError("rendezvous must be a dictionary", ("rendezvous",))

        # Before MSC4388 was accepted, the rendezvous API was configured with
        # options in `experimental_features`. These are still honoured if the
        # stable option is not set.
        #
        # TODO: Remove support for these, along with the unstable endpoints.
        # See https://github.com/element-hq/synapse/issues/19433
        experimental = config.get("experimental_features") or {}
        for option, replacement in DEPRECATED_EXPERIMENTAL_OPTIONS.items():
            if option in experimental:
                logger.warning(
                    "The 'experimental_features.%s' option is deprecated and will be "
                    "removed in a future version of Synapse. Please use '%s' instead.",
                    option,
                    replacement,
                )

        def get_option(key: str, default: Any) -> tuple[Any, tuple[str, ...]]:
            """Get the value of an option, falling back to the deprecated
            experimental option and then to the default. Also returns the path
            to the option, for use in error messages."""
            if key in rendezvous:
                return rendezvous[key], ("rendezvous", key)
            experimental_key = f"msc4388_{key}"
            if experimental_key in experimental:
                return experimental[experimental_key], (
                    "experimental_features",
                    experimental_key,
                )
            return default, ("rendezvous", key)

        mas_enabled = (config.get("matrix_authentication_service") or {}).get(
            "enabled", False
        )

        # The rendezvous API is only of use for signing in with a QR code, which
        # requires the OAuth 2.0 API provided by MAS. It is enabled by default
        # when MAS is, allowing either a signed in device or a new device to
        # display the QR code.
        mode, mode_path = get_option("mode", "open" if mas_enabled else "off")
        # YAML parses an unquoted `off` as the boolean `False`, so accept that
        # as meaning "off".
        if mode is False:
            mode = "off"
        if mode not in ("off", "open", "authenticated"):
            raise ConfigError(
                "rendezvous.mode must be one of 'off', 'open' or 'authenticated'",
                mode_path,
            )
        self.enabled: bool = mode != "off"
        self.requires_authentication: bool = mode == "authenticated"

        if self.enabled and not mas_enabled:
            raise ConfigError(
                "The rendezvous API requires matrix_authentication_service to be enabled",
                mode_path,
            )

        # How long a rendezvous session lasts before it expires. MSC4388
        # recommends at least 2 minutes for usability, to allow the user time to
        # complete the sign in including any extra steps such as MFA, and at
        # most 5 minutes for security.
        session_ttl, session_ttl_path = get_option("session_ttl", "2m")
        self.session_ttl_ms = self.parse_duration(session_ttl)
        if not 2 * 60 * 1000 <= self.session_ttl_ms <= 5 * 60 * 1000:
            raise ConfigError(
                "rendezvous.session_ttl must be between 2 and 5 minutes",
                session_ttl_path,
            )

        # The maximum number of unauthenticated rendezvous sessions that can be
        # live at once. New unauthenticated sessions are refused while at this
        # limit, rather than evicting live ones, so that sign ins in progress
        # cannot be disrupted. Each session uses up to around 32KiB, for its
        # payload and the transaction IDs recorded against it.
        max_sessions, max_sessions_path = get_option(
            "max_unauthenticated_sessions", 1000
        )
        if (
            not isinstance(max_sessions, int)
            or isinstance(max_sessions, bool)
            or max_sessions < 1
        ):
            raise ConfigError(
                "rendezvous.max_unauthenticated_sessions must be a positive integer",
                max_sessions_path,
            )
        self.max_unauthenticated_sessions: int = max_sessions
