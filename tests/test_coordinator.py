"""Tests for the coordinator's update cycle: error handling and concurrency.

Requires the Home Assistant test harness and aiophyn; skipped otherwise.
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from aiophyn.errors import AuthenticationError, RequestError  # noqa: E402
from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402
from homeassistant.helpers.update_coordinator import UpdateFailed  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.phyn.const import DOMAIN  # noqa: E402
from custom_components.phyn.update_coordinator import (  # noqa: E402
    STATE_FETCH_FAILURE_THRESHOLD,
    PhynDataUpdateCoordinator,
)


def make_api() -> MagicMock:
    api = MagicMock()
    api.username = "user@example.com"
    api.alert.get_active_summary = AsyncMock(return_value={})
    api.alert.get_latest = AsyncMock(return_value=[])
    api.mqtt.is_connected.return_value = True
    api.mqtt.pending_acks = {}
    return api


def make_fake_device(device_id: str, home_id: str = "home1", **update_kwargs) -> MagicMock:
    device = MagicMock()
    device.id = device_id
    device.home_id = home_id
    device.ALERT_EVENT_TYPES = ["leak"]
    device.async_update_data = AsyncMock(**update_kwargs)
    return device


def make_coordinator(hass, *devices) -> PhynDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    coordinator = PhynDataUpdateCoordinator(hass, make_api(), entry)
    coordinator._devices.extend(devices)
    return coordinator


async def test_transient_request_error_tolerated_until_threshold(hass):
    """A device RequestError only surfaces after the configured threshold."""
    device = make_fake_device("aa", side_effect=RequestError("boom"))
    coordinator = make_coordinator(hass, device)

    for _ in range(STATE_FETCH_FAILURE_THRESHOLD - 1):
        await coordinator._async_update_data()
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_success_resets_failure_count(hass):
    device = make_fake_device("aa", side_effect=[RequestError("boom"), None, RequestError("boom")])
    coordinator = make_coordinator(hass, device)

    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 0
    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 1


async def test_timeout_counts_as_transient(hass):
    device = make_fake_device("aa", side_effect=TimeoutError())
    coordinator = make_coordinator(hass, device)

    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 1


async def test_failing_device_does_not_block_others(hass):
    bad = make_fake_device("aa", side_effect=RequestError("boom"))
    good = make_fake_device("bb")
    coordinator = make_coordinator(hass, bad, good)

    await coordinator._async_update_data()
    good.async_update_data.assert_awaited_once()


async def test_devices_update_concurrently(hass):
    """Both devices must be in flight at once (sequential would deadlock)."""
    both = asyncio.Event()
    count = 0

    async def update() -> None:
        nonlocal count
        count += 1
        if count == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=1)

    first = make_fake_device("aa", side_effect=update)
    second = make_fake_device("bb", side_effect=update)
    coordinator = make_coordinator(hass, first, second)

    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 0


async def test_device_auth_error_triggers_reauth(hass):
    device = make_fake_device("aa", side_effect=AuthenticationError("nope"))
    coordinator = make_coordinator(hass, device)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_alert_summary_auth_error_triggers_reauth(hass):
    coordinator = make_coordinator(hass, make_fake_device("aa"))
    coordinator.api_client.alert.get_active_summary.side_effect = AuthenticationError("nope")

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_alert_fetch_failure_keeps_previous_alerts(hass):
    coordinator = make_coordinator(hass, make_fake_device("aa"))
    coordinator._alert_latest_by_home["home1"] = [{"id": "old"}]
    coordinator.api_client.alert.get_latest.side_effect = RequestError("boom")

    await coordinator._async_update_data()
    assert coordinator._alert_latest_by_home["home1"] == [{"id": "old"}]


async def test_alert_types_are_unioned_per_home(hass):
    first = make_fake_device("aa", home_id="h1")
    second = make_fake_device("bb", home_id="h1")
    second.ALERT_EVENT_TYPES = ["battery", "leak"]
    other = make_fake_device("cc", home_id="h2")
    other.ALERT_EVENT_TYPES = []
    coordinator = make_coordinator(hass, first, second, other)

    await coordinator._async_update_data()
    get_latest = coordinator.api_client.alert.get_latest
    get_latest.assert_awaited_once()
    assert get_latest.await_args.args[1] == "h1"
    assert get_latest.await_args.kwargs["alert_type"] == ["battery", "leak"]
