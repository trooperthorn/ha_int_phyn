"""Tests for how the config flow reports sign-in failures.

Requires the Home Assistant test harness and aiophyn; skipped otherwise.
"""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from aiophyn.errors import AuthenticationError, RequestError  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from homeassistant.config_entries import SOURCE_USER  # noqa: E402
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from pytest_homeassistant.common import MockConfigEntry  # noqa: E402

from custom_components.phyn.const import CONF_DEVICE_IDS, DOMAIN  # noqa: E402

CREDENTIALS = {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "typed"}
GET_API = "custom_components.phyn.config_flow.async_get_api"


def auth_error(code: str | None) -> AuthenticationError:
    """Return aiophyn's error, caused by a sign-in service error *code*."""
    error = AuthenticationError("Unable to authenticate with Phyn")
    if code is not None:
        error.__cause__ = ClientError({"Error": {"Code": code}}, "RespondToAuthChallenge")
    return error


def make_api(**get_homes) -> MagicMock:
    api = MagicMock()
    api.home.get_homes = AsyncMock(**get_homes)
    return api


@pytest.fixture
def entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=4,
        unique_id="user@example.com",
        data={**CREDENTIALS, CONF_PASSWORD: "saved", CONF_DEVICE_IDS: ["aa"]},
    )
    entry.add_to_hass(hass)
    return entry


FAILURES = {
    "wrong-password": ({"side_effect": auth_error("NotAuthorizedException")}, "invalid_auth"),
    "unknown-user": ({"side_effect": auth_error("UserNotFoundException")}, "invalid_auth"),
    "throttled": ({"side_effect": auth_error("TooManyRequestsException")}, "cannot_connect"),
    "unreachable": ({"side_effect": RequestError("down")}, "cannot_connect"),
    "homes-refused": (
        {"return_value": make_api(side_effect=auth_error(None))},
        "cannot_connect",
    ),
    "homes-failed": (
        {"return_value": make_api(side_effect=RequestError("500"))},
        "cannot_connect",
    ),
}


@pytest.mark.parametrize(("api", "expected"), FAILURES.values(), ids=FAILURES.keys())
async def test_user_step_reports_failure(hass, api, expected):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(GET_API, AsyncMock(**api)):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}


@pytest.mark.parametrize(("api", "expected"), FAILURES.values(), ids=FAILURES.keys())
async def test_reauth_reports_failure_then_recovers(hass, entry, api, expected):
    """A rejected login shows an error and the same form still works after."""
    flow = await entry.start_reauth_flow(hass)
    with patch(GET_API, AsyncMock(**api)):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": expected}
    assert entry.data[CONF_PASSWORD] == "saved"

    with (
        patch(GET_API, AsyncMock(return_value=make_api(return_value=[]))),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "typed"
    reload.assert_called_once_with(entry.entry_id)


async def test_reconfigure_with_rejected_login_asks_for_a_new_one(hass, entry):
    """Reconfigure falls back to the login form, and submitting it works."""
    rejected = AsyncMock(side_effect=auth_error("NotAuthorizedException"))
    with patch(GET_API, rejected):
        flow = await entry.start_reconfigure_flow(hass)
        assert flow["step_id"] == "reauth_confirm"
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": "invalid_auth"}

    with (
        patch(GET_API, AsyncMock(return_value=make_api(return_value=[]))),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_PASSWORD] == "typed"
