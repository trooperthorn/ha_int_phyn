"""Support for Phyn Plus Water Monitor sensors."""
from __future__ import annotations

import math
import time
from asyncio import Lock
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import homeassistant.util.dt as dt_util
from aiophyn.errors import AuthenticationError
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_track_time_interval

from ..const import (
    CONF_LOCAL_HOSTS,
    CONF_LOCAL_POLL_INTERVAL,
    DEFAULT_LOCAL_POLL_INTERVAL,
    FIRMWARE_REFRESH_INTERVAL,
    FLOW_MEAN_MAX_AGE,
    HEALTH_TEST_REFRESH_INTERVAL,
    LOCAL_FAILURE_THRESHOLD,
    LOGGER,
    SETTINGS_REFRESH_INTERVAL,
)
from ..entities.base import (
    PhynAlertEvent,
    PhynAlertSensor,
    PhynConnectivitySensor,
    PhynDailyUsageSensor,
    PhynFirmwareUpdateAvailableSensor,
    PhynFirwmwareUpdateEntity,
    PhynPressureSensor,
    PhynSignalStrengthSensor,
    PhynTemperatureSensor,
    PhynTimestampSensor,
)
from ..entities.pp import (
    PhynAutoShutoffModeSwitch,
    PhynAwayModeSwitch,
    PhynConsumptionSensor,
    PhynCurrentFlowRateSensor,
    PhynFlowState,
    PhynLatestLeakTestSensor,
    PhynLeakTestLeakDetected,
    PhynLeakTestSensor,
    PhynLeakTestWarning,
    PhynLocalConnectivitySensor,
    PhynScheduledLeakTestEnabledSwitch,
    PhynValve,
)
from ..jnap import JnapClient, JnapError
from .base import PhynDevice

if TYPE_CHECKING:
    from ..update_coordinator import PhynDataUpdateCoordinator

NAME_WATER_TEMPERATURE = "Current water temperature"
NAME_WATER_PRESSURE = "Current water pressure"

#: Local JNAP ``sov_state_str`` values -> cloud ``sov_status.v`` vocabulary.
LOCAL_SOV_STATE_MAP: dict[str, str] = {
    "opened": "Open",
    "open": "Open",
    "closed": "Close",
    "close": "Close",
    "opening": "Partial",
    "closing": "Partial",
}

#: After a cloud write of ``scheduler_enable``, ignore the device's locally
#: reported value for this long so a device that has not yet synced the change
#: cannot flip the switch back.
SCHEDULER_LOCAL_HOLD_SECONDS = 60

#: State keys the realtime push and local polling also write. A REST state
#: payload that was in flight while one of those sources updated the state is
#: older than what they wrote, so these keys are dropped from it.
REALTIME_STATE_KEYS: frozenset[str] = frozenset({
    "consumption",
    "flow",
    "flow_state",
    "pressure",
    "signal_strength",
    "sov_status",
    "temperature",
})

#: State keys each feed keeps current, in the ``realtime_keys`` vocabulary.
PUSH_KEYS: frozenset[str] = (REALTIME_STATE_KEYS - {"signal_strength"}) | {"last_push"}
LOCAL_KEYS: frozenset[str] = REALTIME_STATE_KEYS | {"scheduler_enable"}

class PhynPlusDevice(PhynDevice):
    """Phyn device object."""

    ALERT_EVENT_TYPES: list[str] = [
        "battery",
        "freeze_warn",
        "high_pressure",
        "leak",
        "offline_leak",
        "periodic_leak",
        "pinhole_leak",
        "temperature",
    ]

    def __init__(
        self,
        coordinator: PhynDataUpdateCoordinator,
        home_id: str,
        device_id: str,
        product_code: str,
        home_name: str = "",
    ) -> None:
        """Initialize the device."""
        super().__init__(coordinator, home_id, device_id, product_code, home_name)
        self._device_state: dict[str, Any] = {
            "flow_state": {
                "v": 0.0,
                "ts": 0,
            }
        }
        self._auto_shutoff: dict[str, Any] = {}
        self._water_usage: dict[str, Any] = {}
        self._last_known_valve_state: bool = True
        self._scheduler_set_ts: float = 0.0
        self._latest_health_test: dict[str, Any] | None = None
        self._rt_device_state: dict[str, Any] = {}
        self._state_lock: Lock = Lock()
        #: Bumped by every realtime (push or local) state write.
        self._rt_generation: int = 0

        # Local (LAN) JNAP access — see LOCAL_ACCESS.md. Configured per device
        # via the integration options (or auto-configured by DHCP discovery).
        local_hosts: dict[str, str] = coordinator.config_entry.options.get(
            CONF_LOCAL_HOSTS, {}
        )
        self._local_host: str | None = local_hosts.get(device_id) or None
        self._local_client: JnapClient | None = (
            JnapClient(self._local_host) if self._local_host else None
        )
        self._local_active: bool = False
        self._local_failures: int = 0
        self._local_poll_interval: int = int(
            coordinator.config_entry.options.get(
                CONF_LOCAL_POLL_INTERVAL, DEFAULT_LOCAL_POLL_INTERVAL
            )
        )
        self._last_push_ts: float | None = None

        self.entities = [
            PhynAlertEvent(self),
            PhynAlertSensor(self, "alert_battery", "Battery Alert", "alert_battery", BinarySensorDeviceClass.BATTERY),
            PhynAlertSensor(self, "alert_freeze_warn", "Freeze Warning Alert", "alert_freeze_warn"),
            PhynAlertSensor(self, "alert_high_pressure", "High Pressure Alert", "alert_high_pressure"),
            PhynAlertSensor(self, "alert_leak", "Leak Alert", "alert_leak"),
            PhynAlertSensor(self, "alert_offline_leak", "Offline Leak Shutoff Alert", "alert_offline_leak"),
            PhynAlertSensor(self, "alert_periodic_leak", "Recurring Flow Alert", "alert_periodic_leak"),
            PhynAlertSensor(self, "alert_pinhole_leak", "Pinhole Leak Alert", "alert_pinhole_leak"),
            PhynAlertSensor(self, "alert_temperature", "Temperature Alert", "alert_temperature"),
            PhynAutoShutoffModeSwitch(self),
            PhynAwayModeSwitch(self),
            PhynConnectivitySensor(self),
            PhynFlowState(self),
            PhynDailyUsageSensor(self),
            PhynCurrentFlowRateSensor(self),
            PhynConsumptionSensor(self),
            PhynFirmwareUpdateAvailableSensor(self),
            PhynFirwmwareUpdateEntity(self),
            PhynLatestLeakTestSensor(self),
            PhynLeakTestLeakDetected(self),
            PhynLeakTestSensor(self),
            PhynLeakTestWarning(self),
            PhynScheduledLeakTestEnabledSwitch(self),
            PhynSignalStrengthSensor(self),
            PhynTemperatureSensor(self, "temperature", NAME_WATER_TEMPERATURE),
            PhynPressureSensor(self, "pressure", NAME_WATER_PRESSURE),
            PhynTimestampSensor(
                self, "last_push", "Last Realtime Update", "last_push_time",
                realtime_keys=frozenset({"last_push"}),
            ),
            PhynValve(self),
        ]
        if self._local_host:
            self.entities.append(PhynLocalConnectivitySensor(self))

    async def async_update_data(self) -> None:
        """Update data via library.

        Alerts come from the coordinator's cache; the REST calls run
        concurrently. Errors propagate to the coordinator, which decides
        whether they are transient.
        """
        await self._update_alerts()
        await self._update_alert_events()
        await self._gather(
            self._update_device_state(),
            self._update_consumption_data(),
            self._run_if_due("settings", SETTINGS_REFRESH_INTERVAL, self._update_settings),
            self._run_if_due(
                "health_tests", HEALTH_TEST_REFRESH_INTERVAL, self._update_device_health_tests
            ),
            self._run_if_due(
                "firmware", FIRMWARE_REFRESH_INTERVAL, self._update_firmware_information
            ),
        )

    async def _update_settings(self) -> None:
        """Refresh auto shutoff and device preferences together."""
        await self._gather(self._update_autoshutoff(), self._update_device_preferences())

    @property
    def consumption(self) -> float | None:
        """Return the cumulative water consumption in gallons.

        Populated by the realtime push feed, local polling, or (when present)
        the REST state — whichever delivers first. Tolerates both the raw
        ``{"v": ...}`` shape and an already-flattened number.
        """
        value: Any = self._device_state.get("consumption")
        if isinstance(value, dict):
            value = value.get("v")
        if not isinstance(value, (int, float)):
            return None
        # Round down to 2 decimal places (matches the app's display).
        return math.floor(value * 100) / 100

    @property
    def consumption_today(self) -> float | None:
        """Return the current consumption for today in gallons."""
        return self._water_usage.get("water_consumption")

    @property
    def current_flow_rate(self) -> float | None:
        """Return current flow rate in gpm.

        The realtime feed reports ``{"v": ...}``; the REST state endpoint may
        instead carry ``{"mean": ...}`` (like pressure/temperature), so both
        are accepted to avoid sitting at unknown until the first push. The
        REST mean summarizes a past window, so one older than
        FLOW_MEAN_MAX_AGE means no recent flow and reads as 0.
        """
        flow = self._device_state.get("flow", {})
        value = flow.get("v")
        if value is None and "mean" in flow:
            age = time.time() - flow.get("ts", 0) / 1000
            value = flow["mean"] if age <= FLOW_MEAN_MAX_AGE.total_seconds() else 0.0
        if not isinstance(value, (int, float)):
            return None
        return round(value, 3)

    @property
    def current_psi(self) -> float:
        """Return the current pressure in psi."""
        pressure = self._device_state.get("pressure", {})
        if "v" in pressure:
            return round(pressure["v"], 2)
        return round(pressure.get("mean", 0), 2)

    @property
    def leak_test_running(self) -> bool:
        """Check if a leak test is running"""
        sov_status = self._device_state.get("sov_status", {})
        return sov_status.get("v") == "LeakExp"

    @property
    def last_leak_test_time(self) -> datetime | None:
        """Return when the most recent leak (health) test finished, as UTC.

        The API reports ``end_time`` as an epoch timestamp; the scale
        (seconds vs milliseconds) is normalized defensively.
        """
        if not self._latest_health_test:
            return None
        end_time = self._latest_health_test.get("end_time")
        if not isinstance(end_time, (int, float)) or end_time <= 0:
            return None
        if end_time > 1e12:  # milliseconds epoch
            end_time /= 1000
        return datetime.fromtimestamp(end_time, tz=UTC)

    @property
    def temperature(self) -> float:
        """Return the current temperature in degrees F."""
        temp = self._device_state.get("temperature", {})
        if "v" in temp:
            return round(temp["v"], 2)
        return round(temp.get("mean", 0), 2)

    @property
    def scheduled_leak_test_enabled(self) -> bool | None:
        """Return if the scheduled leak test is enabled"""
        if "scheduler_enable" not in self._device_preferences:
            return None
        scheduler = self._device_preferences.get("scheduler_enable", {})
        return scheduler.get("value") == "true"


    @property
    def alert_battery(self) -> bool:
        return self.has_active_alert("battery")

    @property
    def alert_freeze_warn(self) -> bool:
        return self.has_active_alert("freeze_warn")

    @property
    def alert_high_pressure(self) -> bool:
        return self.has_active_alert("high_pressure")

    @property
    def alert_leak(self) -> bool:
        return self.has_active_alert("leak")

    @property
    def alert_offline_leak(self) -> bool:
        return self.has_active_alert("offline_leak")

    @property
    def alert_periodic_leak(self) -> bool:
        return self.has_active_alert("periodic_leak")

    @property
    def alert_pinhole_leak(self) -> bool:
        return self.has_active_alert("pinhole_leak")

    @property
    def alert_temperature(self) -> bool:
        return self.has_active_alert("temperature")

    @property
    def valve_open(self) -> bool:
        """Return the valve state for the device."""
        if self.valve_changing:
            return self._last_known_valve_state
        sov_status = self._device_state.get("sov_status", {})
        return sov_status.get("v") == "Open"

    @property
    def valve_changing(self) -> bool:
        """Return the valve changing status"""
        sov_status = self._device_state.get("sov_status", {})
        return sov_status.get("v") == "Partial"

    @property
    def mac_addresses(self) -> set[str]:
        """Add the Wi-Fi MAC, which is the device id + 1 on a Phyn Plus."""
        wifi = format_mac(f"{(int(self.id, 16) + 1) & 0xFFFFFFFFFFFF:012x}")
        return super().mac_addresses | {wifi}

    @property
    def online(self) -> bool:
        """Online when locally reachable, else when the cloud says online."""
        return self._local_active or super().online

    @property
    def available(self) -> bool:
        """Available when locally reachable, else when the cloud says online."""
        if self._local_active:
            return True
        return super().available

    @property
    def live_keys(self) -> frozenset[str]:
        """Return the state keys the push feed or local polling keeps current."""
        keys: frozenset[str] = frozenset()
        if self._coordinator.api_client.mqtt.is_connected():
            keys |= PUSH_KEYS
        if self._local_active:
            keys |= LOCAL_KEYS
        return keys

    @property
    def local_host(self) -> str | None:
        """Return the configured local (LAN) host, if any."""
        return self._local_host

    @property
    def local_active(self) -> bool:
        """Return True while local (LAN) polling is healthy."""
        return self._local_active

    @property
    def local_poll_interval(self) -> int:
        """Return the local polling interval (seconds) this device runs at."""
        return self._local_poll_interval

    @property
    def last_push_time(self) -> datetime | None:
        """Return when the last realtime (MQTT push) update arrived, as UTC.

        Stays None until the first push after startup — the key signal when
        debugging sensors that only the realtime feed populates.
        """
        if self._last_push_ts is None:
            return None
        return datetime.fromtimestamp(self._last_push_ts, tz=UTC)

    async def async_setup(self) -> str | None:  # type: ignore[override]
        """Setup a new device coordinator"""
        LOGGER.debug("Setting up coordinator")

        await self._coordinator.api_client.mqtt.add_event_handler("update", self.on_device_update)
        await self._coordinator.async_subscribe_push(f"prd/app_subscriptions/{self._phyn_device_id}")

        if self._local_client is not None:
            LOGGER.debug(
                "Starting local JNAP polling for %s at %s every %ss",
                self._phyn_device_id,
                self._local_host,
                self._local_poll_interval,
            )
            self._coordinator.config_entry.async_on_unload(
                async_track_time_interval(
                    self._coordinator.hass,
                    self._async_local_poll,
                    timedelta(seconds=self._local_poll_interval),
                )
            )
            # Prime immediately rather than waiting a full interval.
            self._coordinator.hass.async_create_task(self._async_local_poll())

        return self._device_state.get("sov_status", {}).get("v")

    async def async_open_valve(self) -> None:
        """Open the shutoff valve, preferring the local path."""
        await self._async_set_valve(True)

    async def async_close_valve(self) -> None:
        """Close the shutoff valve, preferring the local path."""
        await self._async_set_valve(False)

    async def _async_set_valve(self, open_valve: bool) -> None:
        """Actuate the valve locally when possible, falling back to cloud."""
        if self._local_client is not None and self._local_active:
            try:
                await self._local_client.set_valve_state(open_valve)
                LOGGER.debug(
                    "Valve %s command sent locally to %s",
                    "open" if open_valve else "close",
                    self._local_host,
                )
                return
            except JnapError as err:
                LOGGER.warning(
                    "Local valve command to %s failed (%s); falling back to cloud",
                    self._local_host,
                    err,
                )
        if open_valve:
            await self._coordinator.api_client.device.open_valve(self._phyn_device_id)
        else:
            await self._coordinator.api_client.device.close_valve(self._phyn_device_id)

    @staticmethod
    def _local_number(value: Any) -> float | None:
        """Coerce a JNAP/WASP attribute value into a float if possible."""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return None
        return None

    @staticmethod
    def _local_bool(value: Any) -> bool | None:
        """Coerce a JNAP/WASP flag (bool, 0/1, "true"/"false") into a bool."""
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            text = value.strip().lower()
            if text in ("true", "1"):
                return True
            if text in ("false", "0"):
                return False
        return None

    async def _async_local_poll(self, now: Any = None) -> None:
        """Poll the device's local JNAP API and merge telemetry into state."""
        if self._local_client is None:
            return
        try:
            output = await self._local_client.get_attributes()
        except JnapError as err:
            self._local_failures += 1
            if self._local_failures == LOCAL_FAILURE_THRESHOLD:
                LOGGER.warning(
                    "Local polling for %s at %s is failing (%s); "
                    "relying on cloud until it recovers",
                    self._phyn_device_id,
                    self._local_host,
                    err,
                )
                self._local_active = False
                self._write_entity_states()
            return

        was_active = self._local_active
        self._local_failures = 0
        self._local_active = True
        await self._apply_local_attributes(output)
        if not was_active:
            LOGGER.info(
                "Local JNAP polling active for %s at %s",
                self._phyn_device_id,
                self._local_host,
            )
            # Availability of every entity may have changed.
            self._write_entity_states()

    async def _apply_local_attributes(self, output: dict[str, Any]) -> None:
        """Map a JNAP ``attribute/get`` dump onto the cloud state schema."""
        product = output.get("product", {})
        stats = output.get("stats", {})
        if not isinstance(product, dict):
            product = {}
        if not isinstance(stats, dict):
            stats = {}

        update_data: dict[str, Any] = {}

        pressure = self._local_number(product.get("sensor_pressure_1"))
        if pressure is not None:
            update_data["pressure"] = {"v": pressure}

        temperature = self._local_number(product.get("sensor_temperature_1"))
        if temperature is not None:
            update_data["temperature"] = {"v": temperature}

        flow = self._local_number(product.get("sensor_flow"))
        if flow is not None:
            update_data["flow"] = {"v": flow}

        flow_state = product.get("sensor_flow_state")
        if isinstance(flow_state, str) and flow_state:
            update_data["flow_state"] = {"v": flow_state}

        # Local firmware vocabulary ("opened"/"closed") -> the cloud
        # vocabulary the entities test against ("Open"/"Close"/"Partial"/
        # "LeakExp"). Unknown values are deliberately not written so a firmware
        # change cannot flip the valve entity to a wrong state.
        sov_unmapped = False
        if self._local_bool(product.get("sov_plumbing_check_in_progress")) is True:
            update_data["sov_status"] = {"v": "LeakExp"}
        else:
            sov_state = product.get("sov_state_str")
            if isinstance(sov_state, str) and sov_state.lower() in LOCAL_SOV_STATE_MAP:
                update_data["sov_status"] = {"v": LOCAL_SOV_STATE_MAP[sov_state.lower()]}
            elif sov_state:
                # Leave the cloud state throttle alone below so the REST
                # state fetch keeps the valve fresh while local cannot.
                sov_unmapped = True
                LOGGER.debug(
                    "Unmapped local sov_state_str %r for %s",
                    sov_state,
                    self._phyn_device_id,
                )

        # The device reports the leak-test scheduler directly; mirror it into
        # the preferences dict the switch entity reads. Skipped briefly after
        # a cloud write so a device that has not synced yet cannot undo it.
        changed: set[str] = set()
        scheduler = self._local_bool(product.get("scheduler_enable"))
        if (
            scheduler is not None
            and time.time() - self._scheduler_set_ts >= SCHEDULER_LOCAL_HOLD_SECONDS
        ):
            preference = self._device_preferences.setdefault("scheduler_enable", {})
            value = "true" if scheduler else "false"
            if preference.get("value") != value:
                preference["value"] = value
                changed.add("scheduler_enable")

        consumption = self._local_number(product.get("consumption_total"))
        if consumption is not None:
            update_data["consumption"] = math.floor(consumption * 100) / 100

        rssi = self._local_number(stats.get("wifi_sta_rssi"))
        if rssi is not None:
            update_data["signal_strength"] = rssi

        if not update_data:
            LOGGER.debug(
                "Local attribute dump for %s had no mappable fields", self._phyn_device_id
            )
            self._write_entity_states(changed)
            return

        async with self._state_lock:
            self._rt_generation += 1
            changed |= self._changed_keys(update_data)
            self._device_state.update(update_data)
            # Mirror what the MQTT push handler maintains so entities that
            # read the realtime dict (flow state, consumption) stay in sync.
            if "flow_state" in update_data:
                self._rt_device_state["flow_state"] = update_data["flow_state"]
            if "consumption" in update_data:
                self._rt_device_state["consumption"] = {"v": update_data["consumption"]}
            # Refresh the throttle stamp: while local polling is healthy the
            # cloud state endpoint does not need to be hit every cycle. Not
            # when the valve state was unmappable: the cloud must cover it.
            if not sov_unmapped:
                self._device_state["last_updated"] = math.floor(time.time())
            self._update_last_known_valve_state()

        self._write_entity_states(changed)

    def _changed_keys(self, update_data: dict[str, Any]) -> set[str]:
        """Return the keys of *update_data* whose value differs from state."""
        return {
            key for key, value in update_data.items() if self._device_state.get(key) != value
        }

    def _write_entity_states(self, changed: set[str] | None = None) -> None:
        """Push current state to initialized entities.

        With *changed*, only entities whose ``realtime_keys`` intersect it
        are written; pushes arrive every few seconds while water flows, and
        rewriting all ~28 entities each time is wasted work. ``None`` writes
        every entity (availability changes). The coordinator still writes
        every entity on each poll, which bounds any missed dependency.
        """
        if changed is not None and not changed:
            return
        for entity in self.entities:
            if getattr(entity, "hass", None) is None:
                continue
            if changed is not None and not (entity.realtime_keys & changed):
                continue
            entity.async_write_ha_state()
    
    @property
    def autoshutoff_enabled(self) -> bool | None:
        """Return True if auto shutoff enabled"""
        if "auto_shutoff_enable" not in self._auto_shutoff:
            return None
        return bool(self._auto_shutoff["auto_shutoff_enable"])
    
    async def set_autoshutoff_enabled(self, state: bool) -> None:
        LOGGER.debug("Setting auto shutoff state: %s", state)
        await self._coordinator.api_client.device.set_autoshutoff_enabled(self._phyn_device_id, state)
        self._auto_shutoff["auto_shutoff_enable"] = state

    @property
    def away_mode(self) -> bool | None:
        """Return True if device is in away mode."""
        if "leak_sensitivity_away_mode" not in self._device_preferences:
            return None
        return self._device_preferences["leak_sensitivity_away_mode"]["value"] == "true"

    async def set_device_preference(self, name: str, val: str) -> None:
        """Set Device Preference"""
        if name not in ["leak_sensitivity_away_mode", "scheduler_enable"]:
            LOGGER.debug("Tried setting preference for %s but not avialable", name)
            return None
        if val not in ["true", "false"]:
            return None
        params = [{
            "device_id": self._phyn_device_id,
            "name": name,
            "value": val
        }]
        LOGGER.debug("Setting preference '%s' to '%s'", name, val)
        await self._coordinator.api_client.device.set_device_preferences(self._phyn_device_id, params)
        if name == "scheduler_enable":
            self._scheduler_set_ts = time.time()
        self._device_preferences.setdefault(name, {})["value"] = val
    
    async def _update_autoshutoff(self, *_) -> None:
        """Update auto shutoff status"""
        data = await self._coordinator.api_client.device.get_autoshuftoff_status(self._phyn_device_id)
        LOGGER.debug("Autoshutoff info: %s", data)
        self._auto_shutoff.update(data)
    
    async def _update_device_preferences(self, *_) -> None:
        """Update the device preferences from the API"""
        data = await self._coordinator.api_client.device.get_device_preferences(self._phyn_device_id)
        for item in data:
            self._device_preferences.update({item['name']: item})
        #LOGGER.debug("Device Preferences: %s", self._device_preferences)

    async def _update_consumption_data(self, *_) -> None:
        """Update water consumption data from the API."""
        today = dt_util.now().date()
        duration = today.strftime("%Y/%m/%d")
        self._water_usage = await self._coordinator.api_client.device.get_consumption(
            self._phyn_device_id, duration
        )
        LOGGER.debug("Updated Phyn consumption data: %s", self._water_usage)
    
    async def _update_device_health_tests(self, *_) -> None:
        """Update the latest health test"""
        try: 
            data = await self._coordinator.api_client.device.get_health_tests(self._phyn_device_id)
        except AuthenticationError:
            raise
        except Exception as error:  # noqa: BLE001
            # Keep the last good result: one failed fetch should not blank
            # the leak-test sensors until the next refresh.
            LOGGER.warning("Error getting health tests: %s", error)
            return
        latest_test = None
        LOGGER.debug("Health data: %s", data)
        for test in data['data']:
            if latest_test is None or latest_test['end_time'] < test['end_time']:
                latest_test = test
        
        self._latest_health_test = latest_test

    def _update_last_known_valve_state(self) -> None:
        """Update last known valve state from device state. Must be called within _state_lock."""
        sov_status = self._device_state.get("sov_status", {})
        if sov_status.get("v") != "Partial":
            self._last_known_valve_state = sov_status.get("v") == "Open"

    async def _update_device_state(self, *_) -> None:
        """Update the device state from the API.

        The request runs outside ``_state_lock`` so realtime pushes and local
        polls are not held up behind a cloud round trip. If one of them wrote
        state while the request was in flight, its keys are newer than the
        REST payload's and are kept. When the full fetch is skipped, an
        offline ``online_status`` is still re-read on its own.
        """
        generation = self._rt_generation
        state_data = await self._fetch_device_state()
        if state_data is None:
            online_status = await self._fetch_online_status()
            if online_status is not None:
                async with self._state_lock:
                    self._device_state["online_status"] = online_status
            return
        async with self._state_lock:
            if self._rt_generation != generation:
                state_data = {
                    key: value
                    for key, value in state_data.items()
                    if key not in REALTIME_STATE_KEYS
                }
            self._merge_device_state(state_data)
            self._update_last_known_valve_state()

    async def on_device_update(self, device_id, data):
        if device_id == self._phyn_device_id:
            self._last_push_ts = time.time()
            async with self._state_lock:
                self._rt_generation += 1
                self._rt_device_state = data

                update_data = {}
                if "consumption" in data:
                    # Round consumption down to 2 decimal points.
                    update_data.update({"consumption": math.floor(data["consumption"]["v"] * 100) / 100})
                if "flow" in data:
                    update_data.update({"flow": data["flow"]})
                if "flow_state" in data:
                    update_data.update({"flow_state": data["flow_state"]})
                if "sov_state" in data:
                    update_data.update({"sov_status":{"v": data["sov_state"]}})
                if "sensor_data" in data:
                    if "pressure" in data["sensor_data"]:
                        update_data.update({"pressure": data["sensor_data"]["pressure"]})
                    if "temperature" in data["sensor_data"]:
                        update_data.update({"temperature": data["sensor_data"]["temperature"]})
                changed = self._changed_keys(update_data) | {"last_push"}
                self._device_state.update(update_data)
                self._device_state['last_updated'] = math.floor(time.time())
                self._update_last_known_valve_state()
                LOGGER.debug("Updating device %s Device State: %s", self._phyn_device_id, self._device_state)

            self._write_entity_states(changed)
