"""Binary sensor entities for Arctic Spas."""
from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import ArcticSpaCoordinator
from .entity_base import device_info


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: ArcticSpaCoordinator = hass.data[DOMAIN][entry.entry_id]
    caps = coordinator.capabilities

    entities: list[BinarySensorEntity] = [
        ArcticSpaConnectedSensor(coordinator, entry),
    ]
    if caps.has_errors:
        entities.append(ArcticSpaErrorSensor(coordinator, entry))
    if caps.has_exhaust:
        entities.append(ArcticSpaExhaustSensor(coordinator, entry))
    if caps.has_economy:
        entities.append(ArcticSpaEconomySensor(coordinator, entry))
    if caps.has_rfid:
        entities.append(ArcticSpaRfidSensor(coordinator, entry))
    if caps.has_peak_settings:
        entities.append(ArcticSpaPeakModeSensor(coordinator, entry))

    async_add_entities(entities)

    # Some controllers send Spa Boy telemetry even without cfgSB (issue #5).
    pending = {
        "spaboy_connected": ArcticSpaSpaBoyConnected,
        "spaboy_producing": ArcticSpaChlorineProduction,
    }

    @callback
    def discover_spaboy() -> None:
        data = coordinator.data or {}
        found = [key for key in pending if caps.spaboy or data.get(key) is not None]
        if found:
            async_add_entities([pending.pop(key)(coordinator, entry) for key in found])

    discover_spaboy()
    if pending:
        entry.async_on_unload(coordinator.async_add_listener(discover_spaboy))


class ArcticSpaConnectedSensor(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """Reports whether the spa is online and reachable.

    In Cloud mode, connected is derived from the MQTT connection-status topic
    and AWS presence events. In Direct mode, connected is set by the WebSocket
    client based on connection state.
    """

    _attr_has_entity_name = True
    _attr_name = "Connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_connected"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("connected"))

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        attrs: dict = {}
        # MQTT mode populates these; REST/Local do not.
        if "broker_connected" in data:
            attrs["broker_connected"] = data["broker_connected"]
        if "spa_online" in data:
            attrs["spa_online"] = data["spa_online"]
        return attrs


class ArcticSpaErrorSensor(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """On when the spa is reporting one or more active error codes."""

    _attr_has_entity_name = True
    _attr_name = "Problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_problem"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def is_on(self) -> bool:
        errors = (self.coordinator.data or {}).get("errors", [])
        return bool(errors)

    @property
    def extra_state_attributes(self) -> dict:
        errors = (self.coordinator.data or {}).get("errors", [])
        return {"error_codes": ", ".join(errors) if errors else "none"}


class ArcticSpaExhaustSensor(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """On when the spa exhaust fan is running (cooling after heater overshoot)."""

    _attr_has_entity_name = True
    _attr_name = "Exhaust Fan"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_exhaust"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("exhaust"))


class ArcticSpaEconomySensor(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """On when economy (energy-savings schedule) mode is active."""

    _attr_has_entity_name = True
    _attr_name = "Economy Mode"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_economy"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("economy"))


class ArcticSpaSpaBoyConnected(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """The Spa Boy module link, separate from HA's connection to the spa."""

    _attr_has_entity_name = True
    _attr_name = "SpaBoy Connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_spaboy_connected"
        self._attr_device_info = device_info(entry, coordinator.capabilities)
        self._previous = self.is_on
        self._disconnects = 0
        self._last_disconnect: str | None = None
        self._last_reconnect: str | None = None

    @property
    def available(self) -> bool:
        return super().available and (self.coordinator.data or {}).get("connected") is not False

    @property
    def is_on(self) -> bool | None:
        return (self.coordinator.data or {}).get("spaboy_connected")

    @callback
    def _handle_coordinator_update(self) -> None:
        current = self.is_on if self.available else None
        if current is False and self._previous is True:
            self._disconnects += 1
            self._last_disconnect = dt_util.utcnow().isoformat()
        elif current is True and self._previous is False:
            self._last_reconnect = dt_util.utcnow().isoformat()
        self._previous = current
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {
            "disconnects_since_setup": self._disconnects,
            "last_disconnect": self._last_disconnect,
            "last_reconnect": self._last_reconnect,
            "firmware": data.get("spaboy_firmware"),
            "communication_error": data.get("spaboy_communication_error"),
            "status_code": data.get("spaboy_status"),
        }


class ArcticSpaChlorineProduction(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """Actual chlorine generation, independent of ORP and the boost request."""

    _attr_has_entity_name = True
    _attr_name = "SpaBoy Chlorine Production"
    _attr_icon = "mdi:flask"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_spaboy_producing"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def available(self) -> bool:
        data = self.coordinator.data or {}
        return (
            super().available
            and data.get("connected") is not False
            and data.get("spaboy_connected") is not False
        )

    @property
    def is_on(self) -> bool | None:
        return (self.coordinator.data or {}).get("spaboy_producing")

    @property
    def extra_state_attributes(self) -> dict:
        data = self.coordinator.data or {}
        return {
            "boost_active": data.get("spaboy_boost"),
            "electrode_voltage_mv": data.get("spaboy_voltage_mv"),
            "electrode_1_current_ma": data.get("spaboy_current_1_ma"),
            "electrode_2_current_ma": data.get("spaboy_current_2_ma"),
        }


class ArcticSpaRfidSensor(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """On when the RFID reader is present and communicating with the controller."""

    _attr_has_entity_name = True
    _attr_name = "RFID Reader"
    _attr_icon = "mdi:card-account-details"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_rfid_communicating"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("rfid_communicating"))


class ArcticSpaPeakModeSensor(CoordinatorEntity[ArcticSpaCoordinator], BinarySensorEntity):
    """On when the peak-pricing schedule has at least one active day."""

    _attr_has_entity_name = True
    _attr_name = "Peak Mode"
    _attr_icon = "mdi:clock-time-eight"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_peak_mode_enabled"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def is_on(self) -> bool:
        return bool((self.coordinator.data or {}).get("peak_mode_enabled"))

    @property
    def extra_state_attributes(self) -> dict:
        return (self.coordinator.data or {}).get("peak_schedule") or {}
