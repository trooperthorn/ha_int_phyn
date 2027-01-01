"""Phyn device object."""
from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from aiohttp import ClientConnectionError, ClientSSLError
from aiophyn.api import API
from aiophyn.errors import AuthenticationError, RequestError
from botocore.exceptions import ConnectionError as BotocoreConnectionError
from botocore.exceptions import HTTPClientError as BotocoreHTTPClientError
from botocore.exceptions import SSLError as BotocoreSSLError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

from .const import (
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DEVICE_UPDATE_TIMEOUT,
    LOGGER,
)
from .const import (
    DOMAIN as PHYN_DOMAIN,
)
from .devices.pc import PhynClassicDevice
from .devices.pp import PhynPlusDevice
from .devices.pw import PhynWaterSensorDevice
from .exceptions import is_login_rejected
from .push import async_resubscribe, async_subscribe, unacked_topics

MQTT_DOWN_RECONNECT_THRESHOLD = 2
MQTT_DOWN_RELOAD_THRESHOLD = 10
STATE_FETCH_FAILURE_THRESHOLD = 3  # ~3 min at 60s polls before surfacing UpdateFailed

if TYPE_CHECKING:
    from .devices.base import PhynDevice


def _auth_failed(error: Exception) -> ConfigEntryAuthFailed:
    """Wrap an aiophyn authentication error for Home Assistant's reauth flow."""
    failure = ConfigEntryAuthFailed(
        translation_domain=PHYN_DOMAIN,
        translation_key="auth_failed",
    )
    failure.__cause__ = error
    return failure


def _is_unreachable(error: BaseException | None) -> bool:
    """Return True when *error* means the Phyn cloud gave no answer.

    A timeout, or a connection that could not be made or was dropped, means
    no answer. An HTTP error status, an unusable reply, or a TLS failure
    (certificate verification included) means the cloud answered, so those
    stay errors. aiophyn wraps both aiohttp errors and the sign-in service's
    botocore transport errors and timeouts in ``RequestError``; only that
    wrapper's direct cause is checked.
    """
    if isinstance(error, RequestError):
        error = error.__cause__
    if isinstance(error, TimeoutError):
        return True
    if isinstance(error, ClientConnectionError):
        return not isinstance(error, ClientSSLError)
    if isinstance(error, BotocoreSSLError):
        return False
    return isinstance(error, (BotocoreConnectionError, BotocoreHTTPClientError))


class PhynDataUpdateCoordinator(DataUpdateCoordinator[None]):
    """Update coordinator for Phyn devices"""
    def __init__(
        self,
        hass: HomeAssistant,
        api_client: API,
        config_entry: ConfigEntry,
        update_interval: timedelta | None = None,
    ) -> None:
        """Initialize the device."""
        self.hass: HomeAssistant = hass
        self.api_client: API = api_client
        self.config_entry: ConfigEntry = config_entry
        if update_interval is None:
            update_interval = timedelta(
                seconds=config_entry.options.get(
                    CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
                )
            )
        self._devices: list[PhynDevice] = []
        self._alert_active_summary: dict = {}
        self._alert_latest_by_home: dict[str, list[dict]] = {}
        self._alert_initial_fetch_done: bool = False
        self._mqtt_down_cycles: int = 0
        self._reload_in_progress: bool = False
        self._state_fetch_failures: int = 0
        self._push_topics: set[str] = set()
        self._unacked_cycles: int = 0

        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=f"{PHYN_DOMAIN}-coordinator",
            update_interval=update_interval,
        )
    
    async def async_subscribe_push(self, topic: str) -> None:
        """Subscribe to a device's realtime push topic, surviving reconnects."""
        self._push_topics.add(topic)
        await async_subscribe(self.api_client.mqtt, topic)

    async def _async_check_push_subscriptions(self) -> None:
        """Resend push subscriptions the broker has not acknowledged.

        One poll of grace lets a normal SUBACK arrive before resending.
        """
        mqtt = self.api_client.mqtt
        if not mqtt.is_connected():
            return
        stale = unacked_topics(mqtt, self._push_topics)
        if not stale:
            self._unacked_cycles = 0
            return
        self._unacked_cycles += 1
        if self._unacked_cycles < 2:
            return
        self._unacked_cycles = 0
        LOGGER.info("Resending %d unacknowledged Phyn push subscription(s)", len(stale))
        await async_resubscribe(mqtt, stale)

    def add_device(self, home_id: str, device_id: str, product_code: str, home_name: str = "") -> None:
        """Add a device to the coordinator."""
        if product_code in ["PP1","PP2"]:
            self._devices.append(
                PhynPlusDevice(self, home_id, device_id, product_code, home_name)
            )
        elif product_code in ["PC1"]:
            self._devices.append(
                PhynClassicDevice(self, home_id, device_id, product_code, home_name)
            )
        elif product_code in ["PW1"]:
            self._devices.append(
                PhynWaterSensorDevice(self, home_id, device_id, product_code, home_name)
            )

    @property
    def devices(self) -> list[PhynDevice]:
        """Return list of devices."""
        return self._devices

    async def _async_fetch_alerts(self) -> AuthenticationError | None:
        """Fetch the account alert summary and each home's latest alerts.

        All calls run concurrently. Failures other than a rejected login are
        logged and leave the previous cached alerts in place. Returns the
        error when a request was refused, so the caller can count it.
        """
        api = self.api_client
        # Fetch-limit difference is deliberate, see docs/operations.md.
        alert_limit = 50 if not self._alert_initial_fetch_done else 20

        # Request only the union of alert types declared by devices in each
        # home. Homes with no alert-consuming devices skip the call entirely.
        types_by_home: dict[str, set[str]] = {}
        for device in self._devices:
            types_by_home.setdefault(device.home_id, set()).update(
                device.ALERT_EVENT_TYPES
            )
        homes = [(home_id, sorted(types)) for home_id, types in types_by_home.items() if types]

        summary, *latest = await asyncio.gather(
            api.alert.get_active_summary(api.username, "unresolved"),
            *(
                api.alert.get_latest(
                    api.username, home_id, alert_type=types, limit=alert_limit
                )
                for home_id, types in homes
            ),
            return_exceptions=True,
        )
        results = [summary, *latest]
        refused: AuthenticationError | None = None
        for result in results:
            if isinstance(result, AuthenticationError):
                if is_login_rejected(result):
                    raise _auth_failed(result)
                refused = result
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result

        if isinstance(summary, BaseException):
            LOGGER.warning("Could not fetch alert active summary: %s", summary)
        else:
            self._alert_active_summary = summary
        for (home_id, _types), result in zip(homes, latest, strict=True):
            if isinstance(result, BaseException):
                LOGGER.warning("Could not fetch latest alerts for home %s: %s", home_id, result)
            else:
                self._alert_latest_by_home[home_id] = result

        self._alert_initial_fetch_done = True
        return refused

    async def _async_update_device(self, device: PhynDevice) -> None:
        """Update one device within its time budget."""
        async with asyncio.timeout(DEVICE_UPDATE_TIMEOUT):
            await device.async_update_data()

    async def _async_update_devices(self) -> Exception | None:
        """Update every device concurrently.

        Returns the last transient error (``RequestError``, a refused request
        or a timeout), if any, preferring one where the cloud answered over
        one where it did not; devices that succeeded keep their fresh state
        either way. A rejected login raises ``ConfigEntryAuthFailed`` and
        anything unexpected is re-raised.
        """
        results = await asyncio.gather(
            *(self._async_update_device(device) for device in self._devices),
            return_exceptions=True,
        )
        transient: Exception | None = None
        for device, result in zip(self._devices, results, strict=True):
            if result is None:
                continue
            if is_login_rejected(result):
                raise _auth_failed(result)
            error: Exception
            if isinstance(result, TimeoutError):
                error = TimeoutError(f"Timed out updating Phyn device {device.id}")
            elif isinstance(result, (AuthenticationError, RequestError)) or (
                isinstance(result, Exception) and _is_unreachable(result)
            ):
                error = result
            else:
                raise result
            if transient is None or _is_unreachable(transient):
                transient = error
            LOGGER.debug("Transient error updating %s: %s", device.id, error)
        return transient

    async def _async_update_data(self) -> None:
        """Update data via library."""
        alert_refusal = await self._async_fetch_alerts()

        state_error = await self._async_update_devices() or alert_refusal
        if state_error is not None:
            self._state_fetch_failures += 1
            if self._state_fetch_failures >= STATE_FETCH_FAILURE_THRESHOLD:
                if _is_unreachable(state_error):
                    raise UpdateFailedUnreachable(
                        f"Cannot reach the Phyn cloud: {state_error}"
                    ) from state_error
                raise UpdateFailed(
                    f"Error fetching Phyn device state: {state_error}"
                ) from state_error
            LOGGER.warning(
                "Transient error fetching Phyn device state (%s/%s): %s",
                self._state_fetch_failures,
                STATE_FETCH_FAILURE_THRESHOLD,
                state_error,
            )
            return

        self._state_fetch_failures = 0

        # Reconnect in place first, reload much later; see docs/operations.md.
        mqtt = self.api_client.mqtt
        await self._async_check_push_subscriptions()
        if self._push_topics and not mqtt.is_connected():
            self._mqtt_down_cycles += 1

            # Snapshot aiophyn reconnect state-machine internals for diagnostics.
            # Read defensively (getattr) since these are private aiophyn attributes.
            connect_task = getattr(mqtt, "connect_task", None)
            reconnect_evt = getattr(mqtt, "reconnect_evt", None)
            disconnect_evt = getattr(mqtt, "disconnect_evt", None)
            task_state = (
                "none" if connect_task is None
                else "done" if connect_task.done()
                else "cancelled" if connect_task.cancelled()
                else "running"
            )
            LOGGER.warning(
                "Phyn MQTT disconnected while API is reachable (%s/%s cycles) — "
                "topics=%s task=%s reconnect_evt=%s disconnect_evt=%s pending_acks=%s",
                self._mqtt_down_cycles,
                MQTT_DOWN_RELOAD_THRESHOLD,
                len(getattr(mqtt, "topics", [])),
                task_state,
                reconnect_evt.is_set() if reconnect_evt is not None else "n/a",
                disconnect_evt is not None,
                len(getattr(mqtt, "pending_acks", {})),
            )
            if self._mqtt_down_cycles == MQTT_DOWN_RECONNECT_THRESHOLD:
                LOGGER.warning("Asking aiophyn to reconnect MQTT before resorting to a reload")
                try:
                    mqtt.ensure_connected()
                except Exception as err:
                    LOGGER.warning("MQTT reconnect request failed: %s", err)
            if (
                self._mqtt_down_cycles >= MQTT_DOWN_RELOAD_THRESHOLD
                and not self._reload_in_progress
            ):
                self._reload_in_progress = True
                # Reset the cycle counter now so that if this reload attempt fails
                # the watchdog backs off a full threshold before retrying, instead
                # of staying stuck at ≥ threshold forever.
                self._mqtt_down_cycles = 0
                LOGGER.warning(
                    "Reloading Phyn integration to recover MQTT connection"
                )
                reload_task = self.hass.async_create_task(
                    self.hass.config_entries.async_reload(
                        self.config_entry.entry_id
                    )
                )

                def _on_reload_done(task: Any) -> None:
                    """Clear the reload flag so a future threshold can retry."""
                    self._reload_in_progress = False
                    exc = None
                    with contextlib.suppress(Exception):
                        exc = task.exception()
                    if exc is not None:
                        LOGGER.warning(
                            "Phyn integration reload failed: %s — will retry after %s cycles",
                            exc,
                            MQTT_DOWN_RELOAD_THRESHOLD,
                        )

                reload_task.add_done_callback(_on_reload_done)
        else:
            self._mqtt_down_cycles = 0
    
    async def async_setup(self) -> None:
        """Setup devices."""
        for device in self._devices:
            await device.async_setup()
