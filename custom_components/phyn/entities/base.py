"""Base entity class for Phyn entities."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.event import EventEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityFeature,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfPressure,
    UnitOfRatio,
    UnitOfTemperature,
    UnitOfVolume,
)
from homeassistant.core import callback
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC
from homeassistant.helpers.entity import DeviceInfo, Entity, EntityCategory

from ..const import ALL_ALERT_TYPES, LOGGER
from ..const import DOMAIN as PHYN_DOMAIN

if TYPE_CHECKING:
    from ..devices.base import PhynDevice

WATER_ICON = "mdi:water"
NAME_DAILY_USAGE = "Daily water usage"

class PhynEntity(Entity):
    """A base class for Phyn entities."""

    _attr_force_update = False
    _attr_has_entity_name = True
    _attr_should_poll = False

    #: Device state keys this entity reads. Realtime (push/local) updates
    #: write only the entities whose keys changed; see
    #: ``PhynPlusDevice._write_entity_states``.
    realtime_keys: frozenset[str] = frozenset()

    def __init__(
        self,
        entity_type: str,
        name: str,
        device: PhynDevice,
        **kwargs: Any,
    ) -> None:
        """Init Phyn entity."""
        self._attr_name: str = name
        self._attr_unique_id: str = f"{device.id}_{entity_type}"
        self._device: PhynDevice = device

    @property
    def device_info(self) -> DeviceInfo:
        """Return a device description for device registry."""
        return DeviceInfo(
            identifiers={(PHYN_DOMAIN, self._device.id)},
            manufacturer=self._device.manufacturer,
            model=self._device.model,
            name=self._device.device_name,
            sw_version=self._device.firmware_version,
            connections={(CONNECTION_NETWORK_MAC, mac) for mac in self._device.mac_addresses},
            serial_number=self._device.serial_number
        )

    @property
    def available(self) -> bool:
        """Return True if the device is available and its data is current."""
        return self._data_current and self._device.available

    @property
    def _data_current(self) -> bool:
        """Return True while something still updates what this entity reads.

        That is cloud polling for every entity, or a live feed (push or local
        polling) for those whose ``realtime_keys`` it carries.
        """
        return self._device.coordinator.last_update_success or not (
            self.realtime_keys.isdisjoint(self._device.live_keys)
        )

    async def async_update(self) -> None:
        """Refresh through the coordinator (``homeassistant.update_entity``)."""
        await self._device.coordinator.async_request_refresh()

    async def async_added_to_hass(self) -> None:
        """When entity is added to hass."""
        self.async_on_remove(
            self._device.coordinator.async_add_listener(self.async_write_ha_state)
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Apply an entity_id change in place.

        The coordinator listener is not keyed on the entity_id, so nothing
        needs re-keying.
        """
        super().async_entity_id_changed(old_entity_id)

class PhynAlertSensor(PhynEntity, BinarySensorEntity):
    """Alert sensor"""
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(
        self,
        device: PhynDevice,
        name: str,
        readable_name: str,
        device_property: str,
        device_class: BinarySensorDeviceClass | None = None,
    ) -> None:
        """Initialize Alert Sensor."""
        super().__init__(name, readable_name, device)
        self._device_property: str = device_property
        if device_class is not None:
            self._attr_device_class = device_class

    @property
    def is_on(self) -> bool | None:
        if self._device_property is not None and hasattr(self._device, self._device_property):
            return getattr(self._device, self._device_property)
        return None

class PhynAlertEvent(PhynEntity, EventEntity):
    """HA event entity that fires once for each new Phyn alert.

    Automations can trigger on this entity (platform: event, event_type: leak,
    etc.) to drive mobile-app notifications, TTS, or any other action.
    Unwanted alert types (e.g. temperature, humidity) can be suppressed via the
    integration's Configure dialog so they never reach this entity.
    """

    _attr_event_types: list[str] = list(ALL_ALERT_TYPES.keys())

    def __init__(self, device: PhynDevice) -> None:
        """Initialize the alert event entity."""
        super().__init__("alert_event", "Alert", device)

    @property
    def available(self) -> bool:
        """Ignore stopped polling: an event is momentary, so never stale.

        New alerts are written during the recovery poll, before the
        coordinator counts it as a success. Going by that would drop them.
        """
        return self._device.available

    async def async_added_to_hass(self) -> None:
        """Subscribe to new alerts from the device when added to HA."""
        self.async_on_remove(
            self._device.add_alert_listener(self._handle_alert)
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Apply an entity_id change in place.

        The alert listener is keyed on the device, not the entity_id, so
        nothing needs re-keying.
        """
        super().async_entity_id_changed(old_entity_id)

    def _handle_alert(self, alert: dict) -> None:
        """Receive a new alert dict from the device and fire the HA event."""
        alert_type = alert.get("alert_type") or alert.get("type") or ""
        if alert_type not in self._attr_event_types:
            LOGGER.warning(
                "Phyn: unknown alert type %r received — update ALL_ALERT_TYPES in const.py",
                alert_type,
            )
            return
        self._trigger_event(
            alert_type,
            {
                "alert_id": alert.get("id"),
                "message": alert.get("message") or alert.get("display_message") or "",
            },
        )
        self.async_write_ha_state()


class PhynDailyUsageSensor(PhynEntity, SensorEntity):
    """Monitors the daily water usage."""

    _attr_icon = WATER_ICON
    _attr_native_unit_of_measurement = UnitOfVolume.GALLONS
    _attr_state_class: SensorStateClass = SensorStateClass.TOTAL_INCREASING
    _attr_device_class = SensorDeviceClass.WATER

    def __init__(self, device: PhynDevice) -> None:
        """Initialize the daily water usage sensor."""
        super().__init__("daily_consumption", NAME_DAILY_USAGE, device)
        self._state: float | None = None

    @property
    def native_value(self) -> float | None:
        """Return the current daily usage."""
        if self._device.consumption_today is None:  # type: ignore[attr-defined]
            return None
        return round(self._device.consumption_today, 1)  # type: ignore[attr-defined]

class PhynFirmwareUpdateAvailableSensor(PhynEntity, BinarySensorEntity):
    """Firmware Update Available Sensor"""
    _attr_device_class = BinarySensorDeviceClass.UPDATE

    def __init__(self, device: PhynDevice) -> None:
        """Initialize Firmware Update Sensor."""
        super().__init__("firmware_update_available", "Firmware Update Available", device)

    @property
    def is_on(self) -> bool | None:
        return self._device.firmware_has_update

class PhynFirwmwareUpdateEntity(PhynEntity, UpdateEntity):
    """Update entity for Phyn devices (read-only — install not supported)."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.RELEASE_NOTES

    def __init__(self, device: PhynDevice) -> None:
        """Initialize Firmware Update Entity."""
        super().__init__("firmware_update", "Firmware Update", device)

    @property
    def installed_version(self) -> str | None:
        return self._device.firmware_version

    @property
    def latest_version(self) -> str | None:
        return self._device.firmware_latest_version

    @property
    def release_url(self) -> str | None:
        return self._device.firmware_release_url

    def release_notes(self) -> str | None:
        return "Firmware updates must be performed through the Phyn app."


class PhynSwitchEntity(PhynEntity, SwitchEntity):
    """Switch class for the Phyn Away Mode."""

    def __init__(
        self,
        entity_type: str,
        name: str,
        device: PhynDevice,
        **kwargs: Any,
    ) -> None:
        """Initialize the Phyn Away Mode switch."""
        super().__init__(entity_type, name, device)
        self._preference_name: str | None = None

    @property
    def _state(self) -> bool | None:
        """Switch State"""
        raise NotImplementedError()

    @property
    def is_on(self) -> bool | None:
        """Return True if away mode is on."""
        return self._state

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the preference."""
        await self._device.set_device_preference(self._preference_name, "true")  # type: ignore[attr-defined]
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the preference."""
        await self._device.set_device_preference(self._preference_name, "false")  # type: ignore[attr-defined]
        self.async_write_ha_state()

class PhynConnectivitySensor(PhynEntity, BinarySensorEntity):
    """Reports whether the device is currently connected to the Phyn cloud.

    Deliberately always ``available`` — this entity's job is to report the
    offline state that makes every other entity of the device unavailable.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, device: PhynDevice) -> None:
        """Initialize the connectivity sensor."""
        super().__init__("online", "Online", device)

    @property
    def available(self) -> bool:
        """Always available so the offline state itself can be observed."""
        return True

    @property
    def is_on(self) -> bool:
        """Return True when the device is online with the Phyn cloud."""
        return self._device.online


class PhynSignalStrengthSensor(PhynEntity, SensorEntity):
    """WiFi signal strength of the device (diagnostic, disabled by default)."""

    realtime_keys = frozenset({"signal_strength"})

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_state_class: SensorStateClass = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, device: PhynDevice) -> None:
        """Initialize the signal strength sensor."""
        super().__init__("signal_strength", "Signal Strength", device)

    @property
    def native_value(self) -> float | None:
        """Return the current RSSI reading."""
        return self._device.rssi


class PhynTimestampSensor(PhynEntity, SensorEntity):
    """Generic timestamp sensor backed by a device property returning a datetime."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        device: PhynDevice,
        name: str,
        readable_name: str,
        device_property: str,
        realtime_keys: frozenset[str] = frozenset(),
    ) -> None:
        """Initialize the timestamp sensor."""
        super().__init__(name, readable_name, device)
        self._device_property: str = device_property
        self.realtime_keys = realtime_keys

    @property
    def native_value(self) -> datetime | None:
        """Return the timestamp from the configured device property."""
        return getattr(self._device, self._device_property, None)


class PhynHumiditySensor(PhynEntity, SensorEntity):
    """Monitors the humidty."""

    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = UnitOfRatio.PERCENTAGE
    _attr_state_class: SensorStateClass = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        device: PhynDevice,
        name: str,
        readable_name: str,
        device_property: str | None = None
    ) -> None:
        """Initialize the humidity sensor."""
        super().__init__(name, readable_name, device)
        self._state: float | None = None
        self._device_property: str | None = device_property

    @property
    def native_value(self) -> float | None:
        """Return the current temperature."""
        if self._device_property is not None and hasattr(self._device, self._device_property):
            return getattr(self._device, self._device_property)
        if not hasattr(self._device, "humidity") or self._device.humidity is None:
            return None
        return round(self._device.humidity, 1)

class PhynPressureSensor(PhynEntity, SensorEntity):
    """Monitors the water pressure."""

    realtime_keys = frozenset({"pressure"})

    _attr_device_class = SensorDeviceClass.PRESSURE
    _attr_native_unit_of_measurement = UnitOfPressure.PSI
    _attr_state_class: SensorStateClass = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        device: PhynDevice,
        name: str,
        readable_name: str,
        device_property: str | None = None
    ) -> None:
        """Initialize the pressure sensor."""
        super().__init__(name, readable_name, device)
        self._state: float | None = None
        self._device_property: str | None = device_property

    @property
    def native_value(self) -> float | None:
        """Return the current water pressure."""
        if self._device_property is not None and hasattr(self._device, self._device_property):
            return getattr(self._device, self._device_property)
        if not hasattr(self._device, "current_psi") or self._device.current_psi is None:
            return None
        return round(self._device.current_psi, 1)

class PhynTemperatureSensor(PhynEntity, SensorEntity):
    """Monitors the temperature."""

    realtime_keys = frozenset({"temperature"})

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class: SensorStateClass = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        device: PhynDevice,
        name: str,
        readable_name: str,
        device_property: str | None = None
    ) -> None:
        """Initialize the temperature sensor."""
        super().__init__(name, readable_name, device)
        self._state: float | None = None
        self._device_property: str | None = device_property

    @property
    def native_value(self) -> float | None:
        """Return the current temperature."""
        if self._device_property is not None and hasattr(self._device, self._device_property):
            return getattr(self._device, self._device_property)
        if not hasattr(self._device, "temperature") or self._device.temperature is None:
            return None
        return round(self._device.temperature, 1)

