# SPDX-License-Identifier: Apache-2.0
#
# SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import json
import re
from http import HTTPStatus
from pathlib import Path

import pytest
from ttnn_visualizer.app import (
    _build_spa_client_config,
    _serialize_spa_js_config,
    create_app,
)
from ttnn_visualizer.event_logging import RECORDING_DISABLED_ENV_VAR
from ttnn_visualizer.settings import DefaultConfig, _parse_env_bool
from ttnn_visualizer.tests.fixture_settings import base_test_settings
from ttnn_visualizer.tests.frontend_parity import typescript_interface_keys
from ttnn_visualizer.utils import parse_tcp_port

_SERVER_CONFIG_DEFINITIONS = (
    Path(__file__).resolve().parents[3] / "src" / "definitions" / "ServerConfig.ts"
)
# Distinctive, so finding it anywhere in a page means the path, or one under it, leaked.
_TT_METAL_HOME_NAME = "operator-tt-metal-checkout"


class _FakeApp:
    def __init__(self, config: dict):
        self.config = config


def _shell_settings(**overrides) -> dict:
    """The settings ``_build_spa_client_config`` reads, local unless overridden."""
    return {
        "SERVER_MODE": False,
        "BASE_PATH": "/",
        "TT_METAL_HOME": None,
        "REPORT_DATA_DIRECTORY": "/reports",
        "SSH_DEFAULT_PORT": 22,
        "SSH_DEFAULT_MEMORY_REPORT_PATH": "",
        "SSH_DEFAULT_PERFORMANCE_PATH": "",
    } | overrides


def _page_shell_app(monkeypatch, tmp_path, **overrides):
    """A production app, which serves the shell from ``catch_all``, with TT_METAL_HOME set.

    The stand-in ``index.html`` holds only the placeholder ``catch_all`` replaces, so
    anything else in a page came from the published config.
    """
    monkeypatch.setenv("FLASK_ENV", "production")
    page_app = create_app(
        settings_override=base_test_settings(
            str(tmp_path),
            TT_METAL_HOME=str(tmp_path / _TT_METAL_HOME_NAME),
            **overrides,
        )
    )
    (tmp_path / "index.html").write_text("<script>/* SERVER_CONFIG */</script>")
    page_app.static_folder = str(tmp_path)
    return page_app


def _published_config(page: str) -> dict:
    match = re.search(r"window\.TTNN_VISUALIZER_CONFIG = (.*);</script>", page)
    assert match is not None, page
    return json.loads(match.group(1))


@pytest.mark.parametrize("env_value, expected", [("false", False), ("true", True)])
def test_a_configured_server_mode_reaches_the_browser_as_a_boolean(
    env_value, expected, monkeypatch
):
    # The boundary the stringification defect crossed: a truthy ``"false"`` on the config
    # object is published straight to the page, where it decides which UI the SPA hides.
    # Built from a real config rather than a hand-written dict so the parse, the override
    # loop and this serialisation stay connected — the tests above pre-suppose a boolean.
    monkeypatch.setenv("SERVER_MODE", env_value)
    # Re-run the class-body parse: it happened at import, long before this test.
    monkeypatch.setattr(
        DefaultConfig, "SERVER_MODE", _parse_env_bool("SERVER_MODE", False)
    )

    config = DefaultConfig()
    config.override_with_env_variables()

    client_config = _build_spa_client_config(_FakeApp(config.to_dict()))

    assert client_config["SERVER_MODE"] is expected
    assert ("SSH_DEFAULT_PORT" in client_config) is not expected


@pytest.mark.parametrize("disabled, expected", [("false", True), ("true", False)])
def test_the_usage_recording_state_reaches_the_browser_as_a_boolean(
    disabled, expected, monkeypatch, event_log_directory
):
    # The SPA has no other way to know whether to post, and the key is published under
    # both postures so that absent can only mean "nothing was inlined".
    monkeypatch.setenv(RECORDING_DISABLED_ENV_VAR, disabled)
    monkeypatch.setattr(DefaultConfig, "SERVER_MODE", False)

    config = DefaultConfig()
    config.override_with_env_variables()

    client_config = _build_spa_client_config(_FakeApp(config.to_dict()))

    assert client_config["USAGE_RECORDING_ACTIVE"] is expected


def test_the_published_usage_state_is_active_in_server_mode(
    monkeypatch, event_log_directory
):
    # `create_app` runs `from_object` before applying `settings_override`, so a snapshot of
    # `USAGE_RECORDING_ACTIVE` is resolved against the pre-override `SERVER_MODE` and reads
    # true for a hosted app. The builder recomputes against the live opt-out state rather
    # than trusting that snapshot.
    monkeypatch.delenv(RECORDING_DISABLED_ENV_VAR, raising=False)

    config = DefaultConfig().to_dict()
    assert config["USAGE_RECORDING_ACTIVE"] is True

    config["SERVER_MODE"] = True

    client_config = _build_spa_client_config(_FakeApp(config))

    assert client_config["USAGE_RECORDING_ACTIVE"] is True


def test_the_usage_recording_state_is_published_under_both_postures(
    event_log_directory,
):
    for server_mode in (False, True):
        client_config = _build_spa_client_config(
            _FakeApp(DefaultConfig().to_dict() | {"SERVER_MODE": server_mode})
        )

        assert "USAGE_RECORDING_ACTIVE" in client_config


def test_build_spa_client_config_includes_ssh_defaults_when_not_server_mode():
    app = _FakeApp(
        _shell_settings(
            SSH_DEFAULT_PORT=45985,
            SSH_DEFAULT_MEMORY_REPORT_PATH="/mem",
            SSH_DEFAULT_PERFORMANCE_PATH="/perf",
        )
    )

    config = _build_spa_client_config(app)

    assert config["SSH_DEFAULT_PORT"] == 45985
    assert config["SSH_DEFAULT_MEMORY_REPORT_PATH"] == "/mem"
    assert config["SSH_DEFAULT_PERFORMANCE_PATH"] == "/perf"
    assert config["REPORT_DATA_DIRECTORY"] == "/reports"
    assert config["SERVER_MODE"] is False


def test_build_spa_client_config_omits_ssh_defaults_under_server_mode():
    app = _FakeApp(
        _shell_settings(
            SERVER_MODE=True,
            SSH_DEFAULT_PORT=45985,
            SSH_DEFAULT_MEMORY_REPORT_PATH="/secret/home/reports",
            SSH_DEFAULT_PERFORMANCE_PATH="/secret/home/perf",
        )
    )

    config = _build_spa_client_config(app)

    assert "SSH_DEFAULT_PORT" not in config
    assert "SSH_DEFAULT_MEMORY_REPORT_PATH" not in config
    assert "SSH_DEFAULT_PERFORMANCE_PATH" not in config
    # The page shell reaches every hosted visitor; the footer that shows it is local-only.
    assert "REPORT_DATA_DIRECTORY" not in config
    assert config["USERNAME"] is None
    assert config["SERVER_MODE"] is True


def test_build_spa_client_config_publishes_the_request_limit():
    app = _FakeApp(_shell_settings(SERVER_MODE=True, MAX_CONTENT_LENGTH=1024))

    config = _build_spa_client_config(app)

    assert config["MAX_CONTENT_LENGTH"] == 1024


@pytest.mark.parametrize("server_mode", [False, True])
@pytest.mark.parametrize(
    "tt_metal_home, expected", [(None, False), ("", False), ("/opt/tt-metal", True)]
)
def test_tt_metal_home_reaches_the_browser_only_as_whether_it_is_set(
    server_mode, tt_metal_home, expected
):
    # Empty is unset, as it is to the path resolver.
    config = _build_spa_client_config(
        _FakeApp(_shell_settings(SERVER_MODE=server_mode, TT_METAL_HOME=tt_metal_home))
    )

    assert config["TT_METAL_HOME_SET"] is expected


@pytest.mark.parametrize("path", ["/", "/operations/12"])
def test_a_hosted_page_shell_never_contains_tt_metal_home(path, monkeypatch, tmp_path):
    # The shell reaches every hosted visitor, and the data directories default to paths
    # under TT_METAL_HOME (#2624). A client-side route takes catch_all's other rule.
    page_app = _page_shell_app(monkeypatch, tmp_path, SERVER_MODE=True)

    response = page_app.test_client().get(path)
    page = response.get_data(as_text=True)

    assert response.status_code == HTTPStatus.OK
    assert _TT_METAL_HOME_NAME not in page
    assert _published_config(page)["TT_METAL_HOME_SET"] is True


def test_a_hosted_page_shell_never_contains_data_directories_under_tt_metal_home(
    monkeypatch, tmp_path
):
    # Their defaults once TT_METAL_HOME is set: publishing one would publish it too.
    generated = tmp_path / _TT_METAL_HOME_NAME / "generated"
    reports = generated / "reports"
    page_app = _page_shell_app(
        monkeypatch,
        tmp_path,
        SERVER_MODE=True,
        APP_DATA_DIRECTORY=str(generated / "ttnn-visualizer"),
        REPORT_DATA_DIRECTORY=str(reports),
        LOCAL_DATA_DIRECTORY=str(reports / "local"),
        REMOTE_DATA_DIRECTORY=str(reports / "remote"),
    )

    response = page_app.test_client().get("/")
    page = response.get_data(as_text=True)

    assert response.status_code == HTTPStatus.OK
    assert _TT_METAL_HOME_NAME not in page
    assert _published_config(page)["TT_METAL_HOME_SET"] is True


def test_a_local_page_shell_still_says_tt_metal_home_is_set(monkeypatch, tmp_path):
    # Direct-report mode keys off it: reading a TT-Metal tree hides upload, sync and delete.
    page_app = _page_shell_app(monkeypatch, tmp_path, SERVER_MODE=False)

    page = page_app.test_client().get("/").get_data(as_text=True)

    assert _published_config(page)["TT_METAL_HOME_SET"] is True


def test_every_key_the_page_shell_publishes_is_one_the_spa_declares():
    # The SPA reads the shell through ``ServerConfig``, so a key renamed on one side only
    # is read by nothing: TT_METAL_HOME_SET would quietly turn direct-report mode off.
    required, optional = typescript_interface_keys(
        _SERVER_CONFIG_DEFINITIONS, "ServerConfig"
    )

    for server_mode in (False, True):
        published = _build_spa_client_config(
            _FakeApp(_shell_settings(SERVER_MODE=server_mode))
        )

        assert set(published) <= required | optional, server_mode


def test_the_spa_config_cannot_leave_out_whether_tt_metal_home_is_set():
    # Required, so tsc fails a getServerConfig branch that drops it: left optional, a
    # dropped mapping reads as unset and quietly turns direct-report mode off.
    required, _ = typescript_interface_keys(_SERVER_CONFIG_DEFINITIONS, "ServerConfig")

    assert "TT_METAL_HOME_SET" in required


def test_serialize_spa_js_config_escapes_script_breakout():
    js = _serialize_spa_js_config(
        {
            "SSH_DEFAULT_MEMORY_REPORT_PATH": "</script><script>alert(1)</script>",
        }
    )

    assert "</script>" not in js
    assert "\\u003c/script>" in js

    match = re.search(r"window\.TTNN_VISUALIZER_CONFIG = (.*);$", js)
    assert match is not None
    payload = json.loads(match.group(1))
    assert (
        payload["SSH_DEFAULT_MEMORY_REPORT_PATH"]
        == "</script><script>alert(1)</script>"
    )


def test_app_config_exposes_ssh_default_settings(client, app):
    assert app.config["SSH_DEFAULT_PORT"] == 22
    assert app.config["SSH_DEFAULT_MEMORY_REPORT_PATH"] == ""
    assert app.config["SSH_DEFAULT_PERFORMANCE_PATH"] == ""


def test_parse_tcp_port_accepts_valid_ports():
    assert parse_tcp_port("1") == 1
    assert parse_tcp_port("65535") == 65535
    assert parse_tcp_port("45985") == 45985


def test_parse_tcp_port_falls_back_for_invalid_values():
    assert parse_tcp_port(None) == 22
    assert parse_tcp_port("") == 22
    assert parse_tcp_port("   ") == 22
    assert parse_tcp_port("not-a-port") == 22
    assert parse_tcp_port("22.5") == 22
    assert parse_tcp_port("0") == 22
    assert parse_tcp_port("65536") == 22
    assert parse_tcp_port("-1", default=45985) == 45985
