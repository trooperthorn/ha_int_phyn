""" Generic Phyn Device"""
from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from aiophyn.errors import AuthenticationError, RequestError
from homeassistant.helpers.device_registry import format_mac

from ..const import (
    CLOUD_STATE_MAX_AGE,
    CONF_EXCLUDED_ALERT_TYPES,
    LOGGER,
    OFFLINE_GRACE,
)

if TYPE_CHECKING:
    from ..update_coordinator import PhynDataUpdateCoordinator

#: Most alert IDs remembered per device. The alert window is at most 50, and
#: every ID still in the window is refreshed each poll, so only IDs that have
#: aged out of the window are ever evicted.
SEEN_ALERT_IDS_MAX = 500


class PhynDevice:
    """Generic Phyn Device"""

    #: Alert types (Phyn API vocabulary) that this device model can emit.
    #: Subclasses override this to declare which types they care about so the
    #: coordinator can request only the relevant union per home.
    ALERT_EVENT_TYPES: list[str] = []

    def __init__(
        self,
        coordinator: PhynDataUpdateCoordinator,
        home_id: str,
        device_id: str,
        product_code: str,
        home_name: str = "",
    ) -> None:
        """Initialize the Phyn device."""
        self._coordinator: PhynDataUpdateCoordinator = coordinator
        self._phyn_home_id: str = home_id
        self._phyn_home_name: str = home_name
        self._phyn_device_id: str = device_id
        self._product_code: str = product_code
        self._manufacturer: str = "Phyn"
        self._device_state: dict[str, Any] = {}
        self._device_preferences: dict[str, dict[str, Any]] = {}
        self._firmware_info: dict[str, Any] = {}
        self._active_alerts: dict[str, int] = {}
        self._latest_device_alerts: list[dict] = []
        self._last_run: dict[str, float] = {}
        self._rest_state_ts: float = 0.0
        self._alert_listeners: list[Callable[[dict], None]] = []
        #: Insertion-ordered set of alert IDs already dispatched (or seeded).
        self._seen_alert_ids: dict[str, None] = {}
        self._alert_seed_done: bool = False
    
    @property
    def mac_addresses(self) -> set[str]:
        """Return the MAC addresses this device is known by on the network.

        Presented as device registry connections so the device is listed as
        linked to the same hardware seen by network integrations such as
        UniFi. The Phyn device id is the MAC without separators.
        """
        return {format_mac(self.id)}

    @property
    def online(self) -> bool:
        """Return True when the Phyn cloud reports the device online."""
        online_status = self._device_state.get("online_status", {})
        return online_status.get("v") == "online"

    @property
    def available(self) -> bool:
        """Return True unless the device has been offline past OFFLINE_GRACE."""
        if self.online:
            return True
        offline_since = self._device_state.get("online_status", {}).get("ts")
        if not isinstance(offline_since, (int, float)):
            return False
        return time.time() - offline_since / 1000 < OFFLINE_GRACE.total_seconds()
    
    @property
    def live_keys(self) -> frozenset[str]:
        """Return the state keys a feed other than cloud polling keeps current."""
        return frozenset()

    @property
    def coordinator(self) -> PhynDataUpdateCoordinator:
        """Return update coordinator"""
        return self._coordinator

    @property
    def _base_device_name(self) -> str:
        """Return model-based device name without any home suffix."""
        return f"{self.manufacturer} {self.model}"

    @property
    def device_name(self) -> str:
        """Return device name, suffixed with the home when multiple homes are in use."""
        name = self._base_device_name
        if self._phyn_home_name:
            return f"{name} - {self._phyn_home_name}"
        return name

    @property
    def firmware_has_update(self) -> bool | None:
        """Return if the firmware has an update"""
        if "fw_version" not in self._firmware_info:
            return None
        fw_version = self._firmware_info.get("fw_version")
        device_fw = self._device_state.get("fw_version")
        if fw_version and device_fw:
            return int(fw_version) > int(device_fw)
        return False

    @property
    def firmware_latest_version(self) -> str | None:
        """Return the latest available firmware version"""
        if "fw_version" not in self._firmware_info:
            return None
        return self._firmware_info["fw_version"]

    @property
    def firmware_release_url(self) -> str | None:
        """Return the URL for the latest release notes"""
        if "release_notes" not in self._firmware_info:
            return None
        return self._firmware_info["release_notes"]

    @property
    def firmware_version(self) -> str:
        """Return the firmware version for the device."""
        return self._device_state.get("fw_version", "")

    @property
    def home_id(self) -> str:
        """Return Phyn home id."""
        return self._phyn_home_id

    @property
    def id(self) -> str:
        """Return Phyn device id."""
        return self._phyn_device_id

    @property
    def manufacturer(self) -> str:
        """Return manufacturer for device."""
        return self._manufacturer

    @property
    def model(self) -> str:
        """Return model for device."""
        return self._device_state.get("product_code", "")

    @property
    def product_code(self) -> str:
        """Return the product code the device was registered with."""
        return self._product_code

    @property
    def rssi(self) -> float | None:
        """Return rssi for device.

        The API reports this either as a plain number or as a
        ``{"v": <value>, "ts": <ts>}`` object depending on device/firmware.
        """
        value = self._device_state.get("signal_strength")
        if isinstance(value, dict):
            value = value.get("v")
        if isinstance(value, (int, float)):
            return value
        return None

    @property
    def serial_number(self) -> str:
        """Return the serial number for the device."""
        return self._device_state.get("serial_number", "")
    
    async def async_setup(self) -> None:
        """Setup the device. Override in subclasses if needed."""
        pass

    async def async_update_data(self) -> None:
        """Update device data. Must be overridden by subclasses."""
        pass

    async def _update_firmware_information(self, *_) -> None:
        self._firmware_info.update(
            (await self._coordinator.api_client.device.get_latest_firmware_info(self._phyn_device_id))[0]
        )
        LOGGER.debug("%s firmware: %s", self.device_name, self._firmware_info)

    def has_active_alert(self, alert_type: str) -> bool:
        """Return True if the given alert type is currently active."""
        return self._active_alerts.get(alert_type, 0) > 0

    def has_ongoing_alert(self, alert_type: str) -> bool:
        """Return True if an ongoing alert of the given type exists in the most
        recently fetched alerts.  Checks ``ongoing: True`` or ``active: "Y"``
        so it catches alerts that have been read/acknowledged in the Phyn app
        but whose underlying condition (e.g. low battery) is still present.
        """
        for alert in self._latest_device_alerts:
            a_type = alert.get("alert_type") or alert.get("type")
            if a_type != alert_type:
                continue
            if alert.get("active") == "Y" or alert.get("ongoing") is True:
                return True
        return False

    def add_alert_listener(self, cb: Callable[[dict], None]) -> Callable[[], None]:
        """Register a callback invoked for each new (unseen, non-excluded) alert.

        Returns a removal function suitable for use with ``async_on_remove``.
        """
        self._alert_listeners.append(cb)
        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._alert_listeners.remove(cb)
        return remove

    async def _update_alerts(self, *_) -> None:
        """Read active alerts for this device from the coordinator's cached summary."""
        self._active_alerts = self._coordinator._alert_active_summary.get(self._phyn_device_id, {})
        LOGGER.debug("Active alerts for %s: %s", self._phyn_device_id, self._active_alerts)

    async def _update_alert_events(self, *_) -> None:
        """Detect new Phyn alerts and dispatch them to registered listeners.

        Uses the ``/alerts/latest`` endpoint (returning rich per-alert objects)
        rather than the active-summary, so each discrete alert occurrence is
        caught exactly once.  On the very first run the existing alert IDs are
        seeded into the seen-set to prevent a notification storm on startup.
        """
        excluded: set[str] = set(
            self._coordinator.config_entry.options.get(CONF_EXCLUDED_ALERT_TYPES, [])
        )

        alerts: list[dict] = self._coordinator._alert_latest_by_home.get(self._phyn_home_id, [])
        LOGGER.debug("Latest alerts (home %s): %d", self._phyn_home_id, len(alerts))

        # Filter to alerts that belong to this device.
        device_alerts = [
            a for a in alerts
            if a.get("device_id") == self._phyn_device_id
        ]

        self._latest_device_alerts = device_alerts

        if not self._alert_seed_done:
            # Record all current IDs so we don't replay history on restart.
            for alert in device_alerts:
                alert_id = alert.get("id")
                if alert_id is not None:
                    self._remember_alert_id(alert_id)
            self._alert_seed_done = True
            LOGGER.debug(
                "Seeded %d existing alert IDs for %s",
                len(self._seen_alert_ids),
                self._phyn_device_id,
            )
            return

        for alert in device_alerts:
            alert_id = alert.get("id")
            if alert_id is None:
                continue
            if self._remember_alert_id(alert_id):
                continue

            alert_type = alert.get("alert_type") or alert.get("type") or ""
            if alert_type in excluded:
                LOGGER.debug("Skipping excluded alert type %r for %s", alert_type, self._phyn_device_id)
                continue

            LOGGER.debug("New alert for %s: %s", self._phyn_device_id, alert)
            for cb in list(self._alert_listeners):
                try:
                    cb(alert)
                except Exception as err:  # noqa: BLE001
                    LOGGER.error("Alert listener error for %s: %s", self._phyn_device_id, err)

    def _remember_alert_id(self, alert_id: str) -> bool:
        """Record *alert_id* as most recently seen; return True if it was known.

        A known ID moves to the newest end, so IDs still in the alert window
        are never evicted. The oldest are dropped past SEEN_ALERT_IDS_MAX so
        the set does not grow for the life of the process.
        """
        known = self._seen_alert_ids.pop(alert_id, False) is None
        self._seen_alert_ids[alert_id] = None
        while len(self._seen_alert_ids) > SEEN_ALERT_IDS_MAX:
            del self._seen_alert_ids[next(iter(self._seen_alert_ids))]
        return known

    @property
    def _state_throttle_seconds(self) -> int:
        """Seconds a state fetch is considered fresh.

        Follows the configured coordinator polling interval (capped at 60 s)
        so users who tighten polling below 60 s actually get a fetch on every
        cycle instead of every other one.
        """
        interval = self._coordinator.update_interval
        seconds = int(interval.total_seconds()) if interval else 60
        return max(1, min(60, seconds))

    def _state_fetch_due(self) -> bool:
        """Return True when the REST state endpoint should be called.

        ``last_updated`` is refreshed by every state source (REST, realtime
        push, local polling), so it alone would let a busy push feed or
        healthy local polling suppress REST indefinitely. REST is the only
        source of some fields (fw_version, online_status, serial_number), so
        it is also fetched whenever the last REST fetch is older than
        CLOUD_STATE_MAX_AGE.
        """
        now = time.time()
        last_updated = self._device_state.get("last_updated")
        if last_updated is None or last_updated <= math.floor(now) - self._state_throttle_seconds:
            return True
        return now - self._rest_state_ts >= CLOUD_STATE_MAX_AGE.total_seconds()

    async def _fetch_device_state(self) -> dict[str, Any] | None:
        """Fetch REST state when due; return None when the fetch was skipped."""
        if not self._state_fetch_due():
            return None
        state: dict[str, Any] = await self._coordinator.api_client.device.get_state(
            self._phyn_device_id
        )
        return state

    def _merge_device_state(self, data: dict[str, Any]) -> None:
        """Merge a REST state payload and stamp both freshness markers."""
        now = time.time()
        self._device_state.update(data)
        self._device_state["last_updated"] = math.floor(now)
        self._rest_state_ts = now

    async def _fetch_online_status(self) -> dict[str, Any] | None:
        """Re-read ``online_status`` while the full REST fetch is skipped.

        Availability follows ``online_status``, which only REST carries. When
        pushes or local polls keep the full fetch skipped, an offline status
        read between two cloud sessions would otherwise stick until
        CLOUD_STATE_MAX_AGE. While the device reads offline, ask REST again and
        return only that key: the rest of the REST payload can be older than
        the live values and must not overwrite them. A failed request is
        logged and skipped; the next poll tries again.
        """
        if self._device_state.get("online_status", {}).get("v", "online") == "online":
            return None
        try:
            state: dict[str, Any] = await self._coordinator.api_client.device.get_state(
                self._phyn_device_id
            )
        except RequestError as err:
            LOGGER.debug("Could not re-check online status of %s: %s", self._phyn_device_id, err)
            return None
        online_status = state.get("online_status")
        return online_status if isinstance(online_status, dict) else None

    async def _update_device_state(self, *_) -> None:
        """Update the device state from the API."""
        data = await self._fetch_device_state()
        if data is not None:
            self._merge_device_state(data)
            return
        online_status = await self._fetch_online_status()
        if online_status is not None:
            self._device_state["online_status"] = online_status

    async def _run_if_due(
        self, key: str, interval: timedelta, func: Callable[[], Awaitable[None]]
    ) -> None:
        """Run *func* when *interval* has passed since its last success.

        Cadences are wall-clock based so they hold whatever the polling
        interval is. A failed run is retried on the next cycle.
        """
        now = time.monotonic()
        last = self._last_run.get(key)
        if last is not None and now - last < interval.total_seconds():
            return
        await func()
        self._last_run[key] = now

    @staticmethod
    async def _gather(*calls: Awaitable[None]) -> None:
        """Run *calls* concurrently and re-raise the first failure.

        Every call finishes before an error is raised, so none is left
        running unobserved. Authentication errors take precedence so a
        rejected login always reaches the reauth flow.
        """
        results = await asyncio.gather(*calls, return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        if not errors:
            return
        for error in errors:
            if isinstance(error, AuthenticationError):
                raise error
        raise errors[0]
