"""Tests for entity availability once cloud polling stops delivering.

Requires homeassistant and aiophyn; skipped otherwise.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from custom_components.phyn.devices.pp import PhynPlusDevice  # noqa: E402
from custom_components.phyn.devices.pw import PhynWaterSensorDevice  # noqa: E402

#: Phyn Plus entities the realtime push keeps current without polling.
PUSHED = {
    "consumption", "current_flow_rate", "last_push", "leak_test_running",
    "pressure", "shutoff_valve", "temperature", "water_flow_state",
}
#: Documented as never going unavailable, plus the alert event: an event is
#: momentary, and hiding it would swallow an alert from the recovery poll.
ALWAYS = {"alert_event", "battery_alert", "online"}


def make_device(cls, *, polling: bool, mqtt: bool = False, options: dict | None = None):
    coordinator = MagicMock()
    coordinator.config_entry.options = options or {}
    coordinator.last_update_success = polling
    coordinator.api_client.mqtt.is_connected.return_value = mqtt
    code = "PP2" if cls is PhynPlusDevice else "PW1"
    device = cls(coordinator, "home1", "28f537aabbcc", code)
    device._device_state["online_status"] = {"v": "online"}
    return device


def available(device) -> set[str]:
    return {
        e.unique_id.removeprefix(f"{device.id}_") for e in device.entities if e.available
    }


def everything(device) -> set[str]:
    return {e.unique_id.removeprefix(f"{device.id}_") for e in device.entities}


@pytest.mark.parametrize("cls", [PhynPlusDevice, PhynWaterSensorDevice])
def test_everything_available_while_polling(cls):
    device = make_device(cls, polling=True)
    assert available(device) == everything(device)


def test_water_sensor_unavailable_when_polling_stops():
    """A leak sensor nobody is polling must not keep reading dry.

    The cloud push feed being up changes nothing: PW1s are poll-only.
    """
    device = make_device(PhynWaterSensorDevice, polling=False, mqtt=True)
    assert available(device) <= ALWAYS


def test_phyn_plus_keeps_only_pushed_entities_when_polling_stops():
    device = make_device(PhynPlusDevice, polling=False, mqtt=True)
    assert available(device) == PUSHED | {"alert_event", "online"}


def test_phyn_plus_without_any_feed_is_unavailable():
    device = make_device(PhynPlusDevice, polling=False)
    assert available(device) == {"alert_event", "online"}


def test_local_polling_keeps_its_entities():
    device = make_device(
        PhynPlusDevice, polling=False, options={"local_hosts": {"28f537aabbcc": "192.0.2.1"}}
    )
    device._local_active = True
    assert available(device) == (PUSHED - {"last_push"}) | {
        "alert_event", "local_connection", "online", "scheduled_leak_test_enabled", "signal_strength",
    }
