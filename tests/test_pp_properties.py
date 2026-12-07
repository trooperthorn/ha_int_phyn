"""Unit tests for Phyn Plus device state properties.

Covers the sources/shapes each sensor accepts so push-fed sensors don't sit
at "unknown" when only REST or local data is available. Requires
homeassistant + aiophyn importable (CI installs both); skipped otherwise.
"""
import math
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from custom_components.phyn.devices.pp import PhynPlusDevice  # noqa: E402
from custom_components.phyn.entities.pp import PhynFlowState  # noqa: E402


def make_device() -> PhynPlusDevice:
    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    return PhynPlusDevice(coordinator, "home1", "28f537aabbcc", "PP2")


def flow_state_entity(device: PhynPlusDevice) -> PhynFlowState:
    return next(e for e in device.entities if isinstance(e, PhynFlowState))


def test_flow_rate_unknown_without_data():
    device = make_device()
    assert device.current_flow_rate is None


def test_flow_rate_from_push_v():
    device = make_device()
    device._device_state["flow"] = {"v": 1.2345}
    assert device.current_flow_rate == 1.234


def test_flow_rate_from_recent_rest_mean():
    device = make_device()
    device._device_state["flow"] = {"mean": 0.5, "ts": time.time() * 1000 - 60_000}
    assert device.current_flow_rate == 0.5


def test_flow_rate_stale_rest_mean_is_zero():
    """The REST mean is a past window; an old one means nothing is flowing now."""
    device = make_device()
    device._device_state["flow"] = {"mean": 1.45, "ts": time.time() * 1000 - 38 * 60_000}
    assert device.current_flow_rate == 0.0


def test_consumption_unknown_without_data():
    assert make_device().consumption is None


def test_consumption_from_flattened_float():
    device = make_device()
    device._device_state["consumption"] = 123.456
    assert device.consumption == 123.45


def test_consumption_from_raw_dict():
    device = make_device()
    device._device_state["consumption"] = {"v": 9876.543, "ts": 1}
    assert device.consumption == 9876.54


def test_flow_state_ignores_numeric_placeholder():
    device = make_device()
    # __init__ seeds flow_state with a numeric placeholder — not a real state.
    assert flow_state_entity(device).native_value is None


def test_flow_state_prefers_realtime_feed():
    device = make_device()
    device._device_state["flow_state"] = {"v": "off"}
    device._rt_device_state["flow_state"] = {"v": "high"}
    assert flow_state_entity(device).native_value == "high"


def test_flow_state_falls_back_to_device_state():
    device = make_device()
    device._device_state["flow_state"] = {"v": "low"}
    assert flow_state_entity(device).native_value == "low"


def test_last_push_time():
    device = make_device()
    assert device.last_push_time is None
    device._last_push_ts = 1_755_000_000.0
    assert device.last_push_time is not None
    assert device.last_push_time.timestamp() == 1_755_000_000.0


def test_state_throttle_follows_update_interval():
    from datetime import timedelta

    device = make_device()
    device._coordinator.update_interval = timedelta(seconds=30)
    assert device._state_throttle_seconds == 30
    device._coordinator.update_interval = timedelta(seconds=300)
    assert device._state_throttle_seconds == 60
    device._coordinator.update_interval = None
    assert device._state_throttle_seconds == 60


def test_local_poll_interval_from_options():
    from unittest.mock import MagicMock

    from custom_components.phyn.const import CONF_LOCAL_POLL_INTERVAL

    coordinator = MagicMock()
    coordinator.config_entry.options = {CONF_LOCAL_POLL_INTERVAL: 15}
    device = PhynPlusDevice(coordinator, "home1", "28f537aabbcc", "PP2")
    assert device.local_poll_interval == 15
    assert make_device().local_poll_interval == 10


def _offline_for(device, minutes: float) -> None:
    device._device_state["online_status"] = {
        "v": "offline", "ts": (time.time() - minutes * 60) * 1000,
    }


def test_short_outage_keeps_entities_available():
    device = make_device()
    _offline_for(device, 5)
    assert device.online is False
    assert device.available is True


def test_long_outage_marks_entities_unavailable():
    device = make_device()
    _offline_for(device, 45)
    assert device.available is False


def test_valve_unavailable_as_soon_as_offline():
    from custom_components.phyn.entities.pp import PhynValve

    device = make_device()
    _offline_for(device, 1)
    valve = next(e for e in device.entities if isinstance(e, PhynValve))
    assert valve.available is False


def test_online_sensor_reports_raw_state():
    from custom_components.phyn.entities.base import PhynConnectivitySensor

    device = make_device()
    _offline_for(device, 1)
    sensor = next(e for e in device.entities if isinstance(e, PhynConnectivitySensor))
    assert sensor.is_on is False


def test_mac_connections_include_wifi_mac():
    """UniFi sees the PP2 Wi-Fi radio at the device id + 1 (28:..:df:85 for ..DF84)."""
    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    device = PhynPlusDevice(coordinator, "home1", "28F53743DF84", "PP2")
    assert device.mac_addresses == {"28:f5:37:43:df:84", "28:f5:37:43:df:85"}


def test_mac_connections_wrap_last_octet():
    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    device = PhynPlusDevice(coordinator, "home1", "28F53743DFFF", "PP2")
    assert device.mac_addresses == {"28:f5:37:43:df:ff", "28:f5:37:43:e0:00"}


# --- local attribute/get mapping (fw 4.9.5.4 vocabulary) ---


def _valve_entity(device: PhynPlusDevice):
    from custom_components.phyn.entities.pp import PhynValve

    return next(e for e in device.entities if isinstance(e, PhynValve))


async def _apply(device: PhynPlusDevice, product: dict) -> None:
    await device._apply_local_attributes({"product": product, "stats": {}})


async def test_local_sov_opened_maps_to_open():
    device = make_device()
    await _apply(device, {"sov_state_str": "opened"})
    assert device._device_state["sov_status"] == {"v": "Open"}
    assert device.valve_open is True


async def test_local_sov_closed_maps_to_close():
    device = make_device()
    await _apply(device, {"sov_state_str": "closed"})
    assert device._device_state["sov_status"] == {"v": "Close"}
    assert device.valve_open is False


async def test_local_sov_transitional_maps_to_partial():
    device = make_device()
    await _apply(device, {"sov_state_str": "opened"})
    await _apply(device, {"sov_state_str": "closing"})
    assert device.valve_changing is True
    # last known state is held while changing
    assert device.valve_open is True


async def test_local_plumbing_check_maps_to_leakexp():
    device = make_device()
    await _apply(device, {"sov_state_str": "closed", "sov_plumbing_check_in_progress": True})
    assert device.leak_test_running is True


async def test_local_unknown_sov_value_does_not_overwrite_state():
    device = make_device()
    device._device_state["sov_status"] = {"v": "Open"}
    await _apply(device, {"sov_state_str": "wedged", "sensor_pressure_1": 44.0})
    assert device._device_state["sov_status"] == {"v": "Open"}
    assert device.current_psi == 44.0


async def test_local_scheduler_enable_feeds_preference_switch():
    device = make_device()
    assert device.scheduled_leak_test_enabled is None
    await _apply(device, {"scheduler_enable": True})
    assert device.scheduled_leak_test_enabled is True
    await _apply(device, {"scheduler_enable": False})
    assert device.scheduled_leak_test_enabled is False


@pytest.mark.parametrize("flag", [True, 1, "true", "1"])
async def test_local_plumbing_check_accepts_truthy_encodings(flag):
    device = make_device()
    await _apply(device, {"sov_state_str": "closed", "sov_plumbing_check_in_progress": flag})
    assert device.leak_test_running is True


@pytest.mark.parametrize("flag", [False, 0, "false", "0", None, "maybe", 2])
async def test_local_plumbing_check_ignores_falsy_and_unknown(flag):
    device = make_device()
    await _apply(device, {"sov_state_str": "closed", "sov_plumbing_check_in_progress": flag})
    assert device.leak_test_running is False


async def test_local_scheduler_enable_accepts_int_and_string():
    device = make_device()
    await _apply(device, {"scheduler_enable": 1})
    assert device.scheduled_leak_test_enabled is True
    await _apply(device, {"scheduler_enable": "false"})
    assert device.scheduled_leak_test_enabled is False


async def test_local_unmapped_sov_leaves_cloud_throttle_alone():
    """An unmappable valve state must not suppress the cloud state fetch."""
    device = make_device()
    await _apply(device, {"sov_state_str": "wedged", "sensor_pressure_1": 44.0})
    assert "last_updated" not in device._device_state
    await _apply(device, {"sov_state_str": "opened", "sensor_pressure_1": 44.0})
    assert "last_updated" in device._device_state


async def test_local_scheduler_held_after_cloud_write():
    """A device that has not synced yet cannot undo a cloud toggle."""
    device = make_device()
    device._coordinator.api_client.device.set_device_preferences = AsyncMock()
    await device.set_device_preference("scheduler_enable", "true")
    await _apply(device, {"scheduler_enable": False})
    assert device.scheduled_leak_test_enabled is True
    device._scheduler_set_ts -= 61
    await _apply(device, {"scheduler_enable": False})
    assert device.scheduled_leak_test_enabled is False


# --- REST state freshness and update cadence ---


def _api_device():
    from datetime import timedelta

    device = make_device()
    device._coordinator.update_interval = timedelta(seconds=60)
    api = device._coordinator.api_client.device
    api.get_state = AsyncMock(return_value={"fw_version": "100"})
    api.get_consumption = AsyncMock(return_value={})
    api.get_autoshuftoff_status = AsyncMock(return_value={})
    api.get_device_preferences = AsyncMock(return_value=[])
    api.get_health_tests = AsyncMock(return_value={"data": []})
    api.get_latest_firmware_info = AsyncMock(return_value=[{}])
    return device, api


async def test_push_does_not_suppress_rest_state_forever():
    """Fields only REST carries (fw_version) still refresh while pushes flow."""
    from custom_components.phyn.const import CLOUD_STATE_MAX_AGE

    device, api = _api_device()
    await device._update_device_state()
    assert api.get_state.await_count == 1

    # A push stamps last_updated; REST is fresh, so no fetch.
    await device.on_device_update(device.id, {"flow": {"v": 1.0}})
    await device._update_device_state()
    assert api.get_state.await_count == 1

    # Once the last REST fetch is older than the max age, fetch despite pushes.
    device._rest_state_ts -= CLOUD_STATE_MAX_AGE.total_seconds()
    await device.on_device_update(device.id, {"flow": {"v": 1.0}})
    await device._update_device_state()
    assert api.get_state.await_count == 2


def _offline_with_live_push(device, api):
    """Put *device* in the state the fix targets: REST read offline, push fresh."""
    device._device_state["online_status"] = {"v": "offline", "ts": 1}
    device._device_state["last_updated"] = math.floor(time.time())
    device._rest_state_ts = time.time()
    api.get_state = AsyncMock(
        return_value={
            "online_status": {"v": "online", "ts": 2},
            "flow": {"mean": 9.9, "ts": 1},
            "fw_version": "300",
        }
    )


async def test_offline_status_rechecked_while_push_flows():
    """A stale offline read does not stick while pushes skip the REST fetch.

    Only online_status is taken from the re-read; the other REST fields can
    be older than the live push values and must not replace them.
    """
    device, api = _api_device()
    await device.on_device_update(device.id, {"flow": {"v": 1.5}})
    _offline_with_live_push(device, api)
    rest_ts = device._rest_state_ts

    await device._update_device_state()

    assert api.get_state.await_count == 1
    assert device._device_state["online_status"] == {"v": "online", "ts": 2}
    assert device.online is True
    assert device._device_state["flow"] == {"v": 1.5}
    assert "fw_version" not in device._device_state
    # A partial read is not a full REST fetch: the max-age clock is unchanged.
    assert device._rest_state_ts == rest_ts


async def test_online_status_not_rechecked_when_online():
    """While the device reads online and pushes flow, REST stays skipped."""
    device, api = _api_device()
    _offline_with_live_push(device, api)
    device._device_state["online_status"] = {"v": "online", "ts": 1}

    await device._update_device_state()

    assert api.get_state.await_count == 0


async def test_online_recheck_failure_is_skipped():
    """A failed re-check keeps the last status and does not fail the poll."""
    from aiophyn.errors import RequestError

    device, api = _api_device()
    _offline_with_live_push(device, api)
    api.get_state = AsyncMock(side_effect=RequestError("boom"))

    await device._update_device_state()

    assert device._device_state["online_status"] == {"v": "offline", "ts": 1}


async def test_online_recheck_auth_error_propagates():
    """An authentication failure still reaches the coordinator's reauth path."""
    from aiophyn.errors import AuthenticationError

    device, api = _api_device()
    _offline_with_live_push(device, api)
    api.get_state = AsyncMock(side_effect=AuthenticationError("denied"))

    with pytest.raises(AuthenticationError):
        await device._update_device_state()


async def test_classic_device_rechecks_offline_status():
    """The re-check lives in the base device, so every model gets it."""
    from datetime import timedelta

    from custom_components.phyn.devices.pc import PhynClassicDevice

    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    coordinator.update_interval = timedelta(seconds=60)
    device = PhynClassicDevice(coordinator, "home1", "28f537ddeeff", "PC1")
    api = coordinator.api_client.device
    _offline_with_live_push(device, api)

    await device._update_device_state()

    assert device._device_state["online_status"] == {"v": "online", "ts": 2}
    assert "fw_version" not in device._device_state


async def test_push_during_rest_fetch_wins():
    """A push that lands while REST is in flight is newer and must be kept.

    Also proves the REST request runs outside the state lock: the push
    handler takes the lock, so holding it during the fetch would deadlock.
    """
    device, api = _api_device()

    async def get_state(_device_id):
        await device.on_device_update(device.id, {"sov_state": "Close"})
        return {"sov_status": {"v": "Open"}, "fw_version": "200"}

    api.get_state = AsyncMock(side_effect=get_state)
    await device._update_device_state()
    assert device._device_state["sov_status"] == {"v": "Close"}
    assert device._device_state["fw_version"] == "200"
    assert device.valve_open is False


async def test_slow_data_refreshes_on_wall_clock_cadence():
    device, api = _api_device()
    await device.async_update_data()
    await device.async_update_data()
    assert api.get_consumption.await_count == 2
    assert api.get_autoshuftoff_status.await_count == 1
    assert api.get_device_preferences.await_count == 1
    assert api.get_health_tests.await_count == 1
    assert api.get_latest_firmware_info.await_count == 1


async def test_failed_slow_fetch_retries_next_cycle_and_propagates():
    from aiophyn.errors import RequestError

    device, api = _api_device()
    api.get_latest_firmware_info = AsyncMock(side_effect=[RequestError("boom"), [{}]])
    with pytest.raises(RequestError):
        await device.async_update_data()
    await device.async_update_data()
    assert api.get_latest_firmware_info.await_count == 2


# --- targeted entity writes, alert-ID memory, health-test retention ---


def _track_writes(device):
    """Mark every entity added to hass and record which ones get written."""
    written: list = []
    for entity in device.entities:
        entity.hass = MagicMock()
        entity.async_write_ha_state = (lambda e=entity: written.append(e))
    return written


async def test_push_writes_only_entities_whose_keys_changed():
    from custom_components.phyn.entities.base import PhynPressureSensor, PhynTimestampSensor
    from custom_components.phyn.entities.pp import PhynCurrentFlowRateSensor

    device = make_device()
    written = _track_writes(device)
    await device.on_device_update(device.id, {"flow": {"v": 1.5}})
    kinds = {type(e) for e in written}
    assert PhynCurrentFlowRateSensor in kinds
    assert PhynTimestampSensor in kinds  # last realtime update
    assert PhynPressureSensor not in kinds
    assert len(written) < len(device.entities)

    # The same value again changes nothing but the push timestamp.
    written.clear()
    await device.on_device_update(device.id, {"flow": {"v": 1.5}})
    assert {type(e) for e in written} == {PhynTimestampSensor}


async def test_local_poll_writes_only_changed_entities():
    from custom_components.phyn.entities.base import PhynPressureSensor

    device = make_device()
    await _apply(device, {"sensor_pressure_1": 44.0, "sensor_temperature_1": 60.0})
    written = _track_writes(device)
    await _apply(device, {"sensor_pressure_1": 45.0, "sensor_temperature_1": 60.0})
    assert [type(e) for e in written] == [PhynPressureSensor]


async def test_local_scheduler_change_writes_switch():
    from custom_components.phyn.entities.pp import PhynScheduledLeakTestEnabledSwitch

    device = make_device()
    written = _track_writes(device)
    await _apply(device, {"scheduler_enable": True})
    assert [type(e) for e in written] == [PhynScheduledLeakTestEnabledSwitch]


async def test_local_recovery_writes_every_entity():
    device = make_device()
    device._local_client = MagicMock()
    device._local_client.get_attributes = AsyncMock(
        return_value={"product": {"sensor_pressure_1": 44.0}, "stats": {}}
    )
    written = _track_writes(device)
    await device._async_local_poll()
    assert set(map(id, written)) == set(map(id, device.entities))


async def test_seen_alert_ids_are_bounded_and_keep_window():
    from custom_components.phyn.devices.base import SEEN_ALERT_IDS_MAX

    device = make_device()
    assert device._remember_alert_id("keep") is False
    for index in range(SEEN_ALERT_IDS_MAX * 2):
        device._remember_alert_id(f"id{index}")
        # "keep" stays in the alert window, so it is refreshed every poll.
        assert device._remember_alert_id("keep") is True
    assert len(device._seen_alert_ids) == SEEN_ALERT_IDS_MAX
    assert "keep" in device._seen_alert_ids
    assert "id0" not in device._seen_alert_ids


async def test_new_alert_dispatched_once():
    device = make_device()
    device._coordinator._alert_latest_by_home = {"home1": []}
    await device._update_alert_events()  # seed
    alert = {"id": "a1", "device_id": device.id, "alert_type": "leak"}
    device._coordinator._alert_latest_by_home = {"home1": [alert]}
    received: list = []
    device.add_alert_listener(received.append)
    await device._update_alert_events()
    await device._update_alert_events()
    assert received == [alert]


async def test_health_test_error_keeps_last_result():
    from aiophyn.errors import RequestError

    device = make_device()
    api = device._coordinator.api_client.device
    api.get_health_tests = AsyncMock(return_value={"data": [{"end_time": 5, "is_leak": False}]})
    await device._update_device_health_tests()
    api.get_health_tests = AsyncMock(side_effect=RequestError("boom"))
    await device._update_device_health_tests()
    assert device._latest_health_test == {"end_time": 5, "is_leak": False}


async def test_health_test_auth_error_propagates():
    from aiophyn.errors import AuthenticationError

    device = make_device()
    device._coordinator.api_client.device.get_health_tests = AsyncMock(
        side_effect=AuthenticationError("nope")
    )
    with pytest.raises(AuthenticationError):
        await device._update_device_health_tests()
