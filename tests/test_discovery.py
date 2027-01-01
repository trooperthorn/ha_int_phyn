"""Tests for DHCP discovery of devices on already-configured accounts.

Requires the Home Assistant test harness and aiophyn; skipped otherwise.
"""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from homeassistant.config_entries import SOURCE_DHCP, SOURCE_IGNORE  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo  # noqa: E402
from pytest_homeassistant.common import MockConfigEntry  # noqa: E402

from custom_components.phyn.const import (  # noqa: E402
    CONF_DEVICE_IDS,
    CONF_LOCAL_HOSTS,
    DOMAIN,
)
from custom_components.phyn.jnap import JnapConnectionError  # noqa: E402

DEVICE_ID = "28F537AABB84"
#: A Phyn Plus leases its address with the device id plus one.
WIFI_MAC = "28f537aabb85"
HOST = "192.0.2.10"


def add_entry(hass, device_id: str = DEVICE_ID, hosts: dict | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=4,
        unique_id="user@example.com",
        data={CONF_DEVICE_IDS: [device_id]},
        options={CONF_LOCAL_HOSTS: hosts} if hosts else {},
    )
    entry.add_to_hass(hass)
    return entry


async def discover(hass, probe: AsyncMock, mac: str = WIFI_MAC):
    with patch("custom_components.phyn.config_flow.async_verify_device", probe):
        return await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_DHCP},
            data=DhcpServiceInfo(ip=HOST, hostname="phynwaterdevice", macaddress=mac),
        )


def reports(device_id: str | None) -> AsyncMock:
    return AsyncMock(return_value={"deviceID": device_id} if device_id else {})


@pytest.mark.parametrize("mac", [WIFI_MAC, DEVICE_ID.lower()], ids=["wifi-mac", "device-id"])
@pytest.mark.parametrize("old", [None, "192.0.2.99"], ids=["no-host", "moved"])
async def test_configured_device_gets_its_local_host(hass, mac, old):
    entry = add_entry(hass, hosts={DEVICE_ID: old} if old else None)
    result = await discover(hass, reports("28:F5:37:AA:BB:84"), mac)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "local_host_configured"
    assert entry.options[CONF_LOCAL_HOSTS] == {DEVICE_ID: HOST}


async def test_configured_device_at_known_host_is_left_alone(hass):
    entry = add_entry(hass, hosts={DEVICE_ID: HOST})
    result = await discover(hass, reports(DEVICE_ID))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.options[CONF_LOCAL_HOSTS] == {DEVICE_ID: HOST}


async def test_ignored_card_does_not_block_local_setup(hass):
    """Someone who ignored the looping card still gets local access."""
    MockConfigEntry(
        domain=DOMAIN, source=SOURCE_IGNORE, unique_id=f"phyn_local_{WIFI_MAC}"
    ).add_to_hass(hass)
    add_entry(hass)
    result = await discover(hass, reports(DEVICE_ID))
    assert result["reason"] == "local_host_configured"


async def test_unknown_device_offers_setup(hass):
    add_entry(hass, device_id="28F537000001")
    result = await discover(hass, reports(DEVICE_ID))
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_ignored_unknown_device_stays_ignored(hass):
    MockConfigEntry(
        domain=DOMAIN, source=SOURCE_IGNORE, unique_id=f"phyn_local_{WIFI_MAC}"
    ).add_to_hass(hass)
    result = await discover(hass, reports(DEVICE_ID))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    "probe", [AsyncMock(side_effect=JnapConnectionError("no answer")), reports(None)]
)
async def test_device_that_does_not_identify_itself_is_dropped(hass, probe):
    add_entry(hass)
    result = await discover(hass, probe)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_phyn_local"
