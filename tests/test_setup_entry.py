"""Tests for config entry setup and unload.

Requires the Home Assistant test harness and aiophyn; skipped otherwise.
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from aiophyn.errors import AuthenticationError, RequestError  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: E402
from homeassistant.helpers import instance_id  # noqa: E402
from pytest_homeassistant.common import MockConfigEntry  # noqa: E402

from custom_components import phyn  # noqa: E402
from custom_components.phyn.const import DOMAIN  # noqa: E402


async def test_setup_before_instance_id_is_cached(hass):
    """Setup works before anything has cached the instance ID in hass.data.

    At startup Phyn can be set up before any other integration has called
    the instance_id helper, so ``hass.data["core.uuid"]`` does not exist yet.
    """
    hass.data.pop("core.uuid", None)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
    )
    entry.add_to_hass(hass)
    client_ids: list[str] = []

    async def fake_get_api(*_args, client_id: str, **_kwargs):
        client_ids.append(client_id)
        raise RequestError("stop after the client ID is built")

    with patch("custom_components.phyn.async_get_api", side_effect=fake_get_api):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # The RequestError means "retry later", not a crash on a missing key.
    assert entry.state is ConfigEntryState.SETUP_RETRY
    uuid = await instance_id.async_get(hass)
    assert client_ids == [f"homeassistant-{uuid}-{entry.entry_id}"]


async def test_unload_survives_a_failing_mqtt_disconnect(hass):
    """An error from the MQTT teardown does not abort the unload."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    client = MagicMock()
    client.mqtt.disconnect_and_wait = AsyncMock(side_effect=RuntimeError("socket gone"))
    entry.runtime_data = MagicMock(client=client)

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ) as unload_platforms:
        assert await phyn.async_unload_entry(hass, entry) is True

    client.mqtt.disconnect_and_wait.assert_awaited_once()
    unload_platforms.assert_awaited_once()


async def test_mqtt_disconnect_that_hangs_is_bounded(hass, caplog):
    """A disconnect that never completes is abandoned after the backstop."""
    async def never_returns():
        await asyncio.Event().wait()

    client = MagicMock()
    client.mqtt.disconnect_and_wait = never_returns

    with patch.object(phyn, "MQTT_DISCONNECT_TIMEOUT", 0.01):
        await phyn._async_disconnect_mqtt(client)

    assert "Timed out waiting for MQTT disconnect" in caplog.text


@pytest.mark.parametrize(
    ("code", "state", "prompts"),
    [
        ("NotAuthorizedException", ConfigEntryState.SETUP_ERROR, 1),
        ("TooManyRequestsException", ConfigEntryState.SETUP_RETRY, 0),
    ],
)
async def test_setup_prompts_only_for_a_rejected_login(hass, code, state, prompts):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=4,
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
    )
    entry.add_to_hass(hass)
    error = AuthenticationError("Unable to authenticate with Phyn")
    error.__cause__ = ClientError({"Error": {"Code": code}}, "RespondToAuthChallenge")

    with patch("custom_components.phyn.async_get_api", side_effect=error):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is state
    assert len(hass.config_entries.flow.async_progress()) == prompts


async def test_setup_retries_when_homes_are_refused_after_login(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=4,
        data={CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.home.get_homes = AsyncMock(side_effect=AuthenticationError("Unauthorized"))

    with patch("custom_components.phyn.async_get_api", AsyncMock(return_value=client)):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.config_entries.flow.async_progress()
