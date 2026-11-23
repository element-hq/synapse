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

from typing import Any, cast

import attr

from synapse.types import JsonDict

from ._base import Config


@attr.s(slots=True, frozen=True, auto_attribs=True)
class RatelimitSettings:
    key: str
    per_second: float
    burst_count: int

    @classmethod
    def parse(
        cls,
        config: dict[str, Any],
        key: str,
        defaults: dict[str, float] | None = None,
    ) -> "RatelimitSettings":
        """Parse config[key] as a new-style rate limiter config.

        The key may refer to a nested dictionary using a full stop (.) to separate
        each nested key. For example, use the key "a.b.c" to parse the following:

        a:
          b:
            c:
              per_second: 10
              burst_count: 200

        If this lookup fails, we'll fallback to the defaults.
        """
        defaults = defaults or {"per_second": 0.17, "burst_count": 3.0}

        rl_config = config
        for part in key.split("."):
            rl_config = rl_config.get(part, {})

        # By this point we should have hit the rate limiter parameters.
        # We don't actually check this though!
        rl_config = cast(dict[str, float], rl_config)

        return cls(
            key=key,
            per_second=rl_config.get("per_second", defaults["per_second"]),
            burst_count=int(rl_config.get("burst_count", defaults["burst_count"])),
        )


@attr.s(auto_attribs=True)
class FederationRatelimitSettings:
    window_size: int = 1000
    sleep_limit: int = 10
    sleep_delay: int = 500
    reject_limit: int = 50
    concurrent: int = 3


class RatelimitConfig(Config):
    section = "ratelimiting"

    def read_config(self, config: JsonDict, **kwargs: Any) -> None:
        # Load the new-style messages config if it exists. Otherwise fall back
        # to the old method.
        if "rc_message" in config:
            self.rc_message = RatelimitSettings.parse(
                config, "rc_message", defaults={"per_second": 0.2, "burst_count": 10.0}
            )
        else:
            self.rc_message = RatelimitSettings(
                key="rc_messages",
                per_second=config.get("rc_messages_per_second", 0.2),
                burst_count=config.get("rc_message_burst_count", 10.0),
            )

        # Load the new-style federation config, if it exists. Otherwise, fall
        # back to the old method.
        if "rc_federation" in config:
            self.rc_federation = FederationRatelimitSettings(**config["rc_federation"])
        else:
            self.rc_federation = FederationRatelimitSettings(
                **{
                    k: v
                    for k, v in {
                        "window_size": config.get("federation_rc_window_size"),
                        "sleep_limit": config.get("federation_rc_sleep_limit"),
                        "sleep_delay": config.get("federation_rc_sleep_delay"),
                        "reject_limit": config.get("federation_rc_reject_limit"),
                        "concurrent": config.get("federation_rc_concurrent"),
                    }.items()
                    if v is not None
                }
            )

        self.rc_registration = RatelimitSettings.parse(config, "rc_registration", {})

        self.rc_registration_token_validity = RatelimitSettings.parse(
            config,
            "rc_registration_token_validity",
            defaults={"per_second": 0.1, "burst_count": 5},
        )

        # It is reasonable to login with a bunch of devices at once (i.e. when
        # setting up an account), but it is *not* valid to continually be
        # logging into new devices.
        self.rc_login_address = RatelimitSettings.parse(
            config,
            "rc_login.address",
            defaults={"per_second": 0.003, "burst_count": 5},
        )
        self.rc_login_account = RatelimitSettings.parse(
            config,
            "rc_login.account",
            defaults={"per_second": 0.003, "burst_count": 5},
        )
        self.rc_login_failed_attempts = RatelimitSettings.parse(
            config,
            "rc_login.failed_attempts",
            {},
        )

        self.federation_rr_transactions_per_room_per_second = config.get(
            "federation_rr_transactions_per_room_per_second", 50
        )

        self.rc_admin_redaction = None
        if "rc_admin_redaction" in config:
            self.rc_admin_redaction = RatelimitSettings.parse(
                config, "rc_admin_redaction", {}
            )

        self.rc_joins_local = RatelimitSettings.parse(
            config,
            "rc_joins.local",
            defaults={"per_second": 0.1, "burst_count": 10},
        )
        self.rc_joins_remote = RatelimitSettings.parse(
            config,
            "rc_joins.remote",
            defaults={"per_second": 0.01, "burst_count": 10},
        )

        # Track the rate of joins to a given room. If there are too many, temporarily
        # prevent local joins and remote joins via this server.
        self.rc_joins_per_room = RatelimitSettings.parse(
            config,
            "rc_joins_per_room",
            defaults={"per_second": 1, "burst_count": 10},
        )

        # Ratelimit cross-user key requests:
        # * For local requests this is keyed by the sending device.
        # * For requests received over federation this is keyed by the origin.
        #
        # Note that this isn't exposed in the configuration as it is obscure.
        self.rc_key_requests = RatelimitSettings.parse(
            config,
            "rc_key_requests",
            defaults={"per_second": 20, "burst_count": 100},
        )

        self.rc_3pid_validation = RatelimitSettings.parse(
            config,
            "rc_3pid_validation",
            defaults={"per_second": 0.003, "burst_count": 5},
        )

        self.rc_invites_per_room = RatelimitSettings.parse(
            config,
            "rc_invites.per_room",
            defaults={"per_second": 0.3, "burst_count": 10},
        )
        self.rc_invites_per_user = RatelimitSettings.parse(
            config,
            "rc_invites.per_user",
            defaults={"per_second": 0.003, "burst_count": 5},
        )

        self.rc_invites_per_issuer = RatelimitSettings.parse(
            config,
            "rc_invites.per_issuer",
            defaults={"per_second": 0.3, "burst_count": 10},
        )

        self.rc_third_party_invite = RatelimitSettings.parse(
            config,
            "rc_third_party_invite",
            defaults={"per_second": 0.0025, "burst_count": 5},
        )

        # Ratelimit create media requests:
        self.rc_media_create = RatelimitSettings.parse(
            config,
            "rc_media_create",
            defaults={"per_second": 10, "burst_count": 50},
        )

        self.remote_media_downloads = RatelimitSettings(
            key="rc_remote_media_downloads",
            per_second=self.parse_size(
                config.get("remote_media_download_per_second", "87K")
            ),
            burst_count=self.parse_size(
                config.get("remote_media_download_burst_count", "500M")
            ),
        )

        self.rc_presence_per_user = RatelimitSettings.parse(
            config,
            "rc_presence.per_user",
            defaults={"per_second": 0.1, "burst_count": 1},
        )

        self.rc_delayed_event_mgmt = RatelimitSettings.parse(
            config,
            "rc_delayed_event_mgmt",
            defaults={"per_second": 1, "burst_count": 5},
        )

        self.rc_room_creation = RatelimitSettings.parse(
            config,
            "rc_room_creation",
            defaults={"per_second": 0.016, "burst_count": 10},
        )

        self.rc_reports = RatelimitSettings.parse(
            config,
            "rc_reports",
            defaults={"per_second": 1, "burst_count": 5},
        )

        self.rc_user_directory = RatelimitSettings.parse(
            config,
            "rc_user_directory",
            defaults={"per_second": 0.016, "burst_count": 200},
        )

        self.rc_profile = RatelimitSettings.parse(
            config,
            "rc_profile",
            defaults={"per_second": 1, "burst_count": 500},
        )

        # The rendezvous API from MSC4388 used to sign in with a QR code. Most
        # requests are ratelimited by client IP address, as they are
        # unauthenticated. Creating a session is ratelimited by requester if
        # authenticated, and by client IP address if not.
        #
        # Before MSC4388 was accepted, these were configured with options in
        # `experimental_features`, which are still honoured if the stable option
        # is not set. `RendezvousConfig` logs a deprecation warning for them.
        #
        # TODO: Remove support for the experimental options.
        # See https://github.com/element-hq/synapse/issues/19433
        experimental = config.get("experimental_features") or {}

        def parse_rendezvous_ratelimit(
            key: str, experimental_key: str, defaults: dict[str, float]
        ) -> RatelimitSettings:
            if key not in config and experimental_key in experimental:
                return RatelimitSettings.parse(
                    {key: experimental[experimental_key]}, key, defaults
                )
            return RatelimitSettings.parse(config, key, defaults)

        # Creating a session is limited more strictly than other requests, so
        # that a single unauthenticated client cannot use up the capacity for
        # live unauthenticated sessions. This is the only limit on how many
        # sessions an authenticated user can hold. With these defaults, a client
        # or user can hold at most around 20 live sessions at once with the
        # default session TTL of 2 minutes, or 40 with the maximum of 5 minutes.
        self.rc_rendezvous_create = parse_rendezvous_ratelimit(
            "rc_rendezvous_create",
            "msc4388_rc_create",
            defaults={"per_second": 0.1, "burst_count": 10},
        )
        # Every other rendezvous request: discovery, and receiving, sending or
        # cancelling on a session. This needs to allow for both devices polling
        # for new payloads, possibly from behind the same IP address.
        self.rc_rendezvous_requests = parse_rendezvous_ratelimit(
            "rc_rendezvous_requests",
            "msc4388_rc_requests",
            defaults={"per_second": 5, "burst_count": 20},
        )
