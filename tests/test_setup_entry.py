"""Tests for config entry setup.

Requires the Home Assistant test harness and aiophyn; skipped otherwise.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("pytest_homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from aiophyn.errors import RequestError  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME  # noqa: E402
from homeassistant.helpers import instance_id  # noqa: E402
from pytest_homeassistant.common import MockConfigEntry  # noqa: E402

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
