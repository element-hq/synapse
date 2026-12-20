#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.

from typing import Any

import yaml
from parameterized import parameterized

from synapse.config import ConfigError
from synapse.config._base import RootConfig
from synapse.config.homeserver import HomeServerConfig
from synapse.config.ratelimiting import RatelimitConfig, RatelimitSettings
from synapse.config.rendezvous import RendezvousConfig
from synapse.types import JsonDict

from tests import unittest

MAS_CONFIG = {
    "matrix_authentication_service": {
        "enabled": True,
        "secret": "secret_value",
        "endpoint": "https://issuer",
    }
}


class RendezvousConfigTestCase(unittest.TestCase):
    def test_default_without_mas(self) -> None:
        """
        Test that the rendezvous API is disabled by default when MAS is not
        enabled.
        """
        config = _read_config({})
        self.assertFalse(config.enabled)

    def test_default_with_mas(self) -> None:
        """
        Test that the rendezvous API is enabled in open mode by default when MAS
        is enabled.
        """
        config = _read_config(MAS_CONFIG)
        self.assertTrue(config.enabled)
        self.assertFalse(config.requires_authentication)

    @parameterized.expand(
        [
            ["off", False, False],
            ["authenticated", True, True],
            ["open", True, False],
        ]
    )
    def test_mode(
        self, mode: str, expected_enabled: bool, expected_requires_auth: bool
    ) -> None:
        config = _read_config(MAS_CONFIG | {"rendezvous": {"mode": mode}})
        self.assertEqual(config.enabled, expected_enabled)
        self.assertEqual(config.requires_authentication, expected_requires_auth)

    def test_invalid_mode(self) -> None:
        with self.assertRaises(ConfigError):
            _read_config(MAS_CONFIG | {"rendezvous": {"mode": "sometimes"}})

    @parameterized.expand([["authenticated", True], ["open", False]])
    def test_enabled_without_mas(self, mode: str, expected_requires_auth: bool) -> None:
        """
        Test that the rendezvous API can be explicitly enabled without MAS.
        """
        config = _read_config({"rendezvous": {"mode": mode}})
        self.assertTrue(config.enabled)
        self.assertEqual(config.requires_authentication, expected_requires_auth)

    def test_off_without_mas(self) -> None:
        config = _read_config({"rendezvous": {"mode": "off"}})
        self.assertFalse(config.enabled)

    @parameterized.expand(
        [
            ["stable", "rendezvous:\n  mode: off\n"],
            ["experimental", "experimental_features:\n  msc4388_mode: off\n"],
        ]
    )
    def test_unquoted_off(self, test_description: str, config_yaml: str) -> None:
        """
        Test that an unquoted `off` in the YAML config, which is parsed as the
        boolean `False`, disables the rendezvous API.
        """
        config = _read_config(MAS_CONFIG | yaml.safe_load(config_yaml))
        self.assertFalse(config.enabled)

    def test_unquoted_on_is_invalid(self) -> None:
        """
        Test that an unquoted `on`, which is parsed as the boolean `True`, is
        rejected as it does not say which mode to use.
        """
        with self.assertRaises(ConfigError):
            _read_config(MAS_CONFIG | yaml.safe_load("rendezvous:\n  mode: on\n"))

    def test_empty_section(self) -> None:
        """
        Test that an empty `rendezvous` section uses the defaults.
        """
        config = _read_config(MAS_CONFIG | yaml.safe_load("rendezvous:\n"))
        self.assertTrue(config.enabled)
        self.assertFalse(config.requires_authentication)

    @parameterized.expand(
        [["off", "off"], ["false", "false"], ["true", "true"], ["list", "[]"]]
    )
    def test_section_not_a_dictionary(self, test_description: str, value: str) -> None:
        """
        Test that a `rendezvous` section which is not a dictionary is rejected,
        rather than being ignored and leaving the API enabled.
        """
        with self.assertRaises(ConfigError):
            _read_config(MAS_CONFIG | yaml.safe_load(f"rendezvous: {value}\n"))

    @parameterized.expand(
        [
            ["default", None, 2 * 60 * 1000],
            ["minimum", "2m", 2 * 60 * 1000],
            ["maximum", "5m", 5 * 60 * 1000],
            ["milliseconds", 200000, 200000],
        ]
    )
    def test_session_ttl(
        self, test_description: str, ttl: str | int | None, expected_ms: int
    ) -> None:
        """
        Test that the session TTL is parsed as a duration.
        """
        rendezvous = {} if ttl is None else {"session_ttl": ttl}
        config = _read_config(MAS_CONFIG | {"rendezvous": rendezvous})
        self.assertEqual(config.session_ttl_ms, expected_ms)

    @parameterized.expand([["too_short", "119s"], ["too_long", "301s"]])
    def test_session_ttl_out_of_range(self, test_description: str, ttl: str) -> None:
        """
        Test that a session TTL outside of the range recommended by the MSC is
        rejected.
        """
        with self.assertRaises(ConfigError):
            _read_config(MAS_CONFIG | {"rendezvous": {"session_ttl": ttl}})

    @parameterized.expand(
        [["zero", 0], ["negative", -1], ["string", "100"], ["bool", True]]
    )
    def test_max_unauthenticated_sessions_invalid(
        self, test_description: str, max_sessions: object
    ) -> None:
        """
        Test that an invalid maximum number of unauthenticated sessions is
        rejected.
        """
        with self.assertRaises(ConfigError):
            _read_config(
                MAS_CONFIG
                | {"rendezvous": {"max_unauthenticated_sessions": max_sessions}}
            )

    @parameterized.expand(
        [
            ["mode", "open", "requires_authentication", False],
            ["session_ttl", "5m", "session_ttl_ms", 5 * 60 * 1000],
            ["max_unauthenticated_sessions", 10, "max_unauthenticated_sessions", 10],
        ]
    )
    def test_deprecated_experimental_option(
        self, option: str, value: Any, attribute: str, expected: Any
    ) -> None:
        """
        Test that the deprecated experimental options are honoured when the
        stable option is not set.
        """
        with self.assertLogs("synapse.config.rendezvous", level="WARNING") as logs:
            config = _read_config(
                MAS_CONFIG | {"experimental_features": {f"msc4388_{option}": value}}
            )
        self.assertEqual(getattr(config, attribute), expected)
        self.assertIn(f"experimental_features.msc4388_{option}", logs.output[0])

    def test_deprecated_experimental_option_invalid(self) -> None:
        """
        Test that an invalid deprecated experimental option is rejected.
        """
        with self.assertRaises(ConfigError):
            _read_config(
                MAS_CONFIG | {"experimental_features": {"msc4388_session_ttl": "1m"}}
            )

    def test_stable_option_takes_precedence(self) -> None:
        config = _read_config(
            MAS_CONFIG
            | {
                "rendezvous": {"session_ttl": "3m"},
                "experimental_features": {"msc4388_session_ttl": "5m"},
            }
        )
        self.assertEqual(config.session_ttl_ms, 3 * 60 * 1000)


class RendezvousRatelimitConfigTestCase(unittest.TestCase):
    def test_defaults(self) -> None:
        config = _read_ratelimit_config({})
        self.assertEqual(
            (
                config.rc_rendezvous_create.per_second,
                config.rc_rendezvous_create.burst_count,
            ),
            (0.1, 10),
        )
        self.assertEqual(
            (
                config.rc_rendezvous_requests.per_second,
                config.rc_rendezvous_requests.burst_count,
            ),
            (5, 20),
        )

    def test_stable_options(self) -> None:
        config = _read_ratelimit_config(
            {
                "rc_rendezvous_create": {"per_second": 1, "burst_count": 2},
                "rc_rendezvous_requests": {"per_second": 3, "burst_count": 4},
                "experimental_features": {
                    "msc4388_rc_create": {"per_second": 5, "burst_count": 6},
                    "msc4388_rc_requests": {"per_second": 7, "burst_count": 8},
                },
            }
        )
        self.assertEqual(
            config.rc_rendezvous_create,
            RatelimitSettings("rc_rendezvous_create", 1, 2),
        )
        self.assertEqual(
            config.rc_rendezvous_requests,
            RatelimitSettings("rc_rendezvous_requests", 3, 4),
        )

    def test_deprecated_experimental_options(self) -> None:
        config = _read_ratelimit_config(
            {
                "experimental_features": {
                    "msc4388_rc_create": {"per_second": 5, "burst_count": 6},
                    "msc4388_rc_requests": {"per_second": 7, "burst_count": 8},
                },
            }
        )
        # The key is unchanged, so that the ratelimiter is the same whichever
        # option is used.
        self.assertEqual(
            config.rc_rendezvous_create,
            RatelimitSettings("rc_rendezvous_create", 5, 6),
        )
        self.assertEqual(
            config.rc_rendezvous_requests,
            RatelimitSettings("rc_rendezvous_requests", 7, 8),
        )


def _generated_config() -> JsonDict:
    return yaml.safe_load(
        HomeServerConfig().generate_config(
            config_dir_path="CONFDIR",
            data_dir_path="/data_dir_path",
            server_name="che.org",
        )
    )


def _read_config(config_values: JsonDict) -> RendezvousConfig:
    config = RendezvousConfig(RootConfig())
    config.read_config(
        _generated_config() | config_values, allow_secrets_in_config=False
    )
    return config


def _read_ratelimit_config(config_values: JsonDict) -> RatelimitConfig:
    config = RatelimitConfig(RootConfig())
    config.read_config(
        _generated_config() | config_values, allow_secrets_in_config=False
    )
    return config
