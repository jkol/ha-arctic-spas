"""Select entities for pump speed, economy mode and SpaBoy."""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import ArcticSpaApiError
from .const import DOMAIN, PUMP1_STATES
from .coordinator import ArcticSpaCoordinator
from .economy import EconomyControl
from .entity_base import device_info

_LOGGER = logging.getLogger(__name__)

_DISABLE_ECONOMY_HOURS = {
    "Follow schedule": 0,
    "1 hour": 1,
    "2 hours": 2,
    "3 hours": 3,
    "4 hours": 4,
    "6 hours": 6,
}

_CL_PRESETS = {
    "Low":  (545, 555),
    "Mid":  (645, 655),
    "High": (745, 755),
}
_ORP_LOW_TO_LEVEL = {v[0]: k for k, v in _CL_PRESETS.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: ArcticSpaCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list = [ArcticSpaPump1Select(coordinator, entry)]
    if coordinator.capabilities.spaboy:
        entities.append(ArcticSpaClRangeSelect(coordinator, entry))
    async_add_entities(entities)
    if economy := coordinator.economy:
        economy.async_when_supported(
            entry,
            lambda: async_add_entities([ArcticSpaDisableEconomy(coordinator, entry, economy)]),
        )


class ArcticSpaDisableEconomy(CoordinatorEntity[ArcticSpaCoordinator], SelectEntity):
    """Pause the economy schedule for the selected duration."""

    _attr_has_entity_name = True
    _attr_name = "Disable economy"
    _attr_icon = "mdi:water-thermometer"
    _attr_options = list(_DISABLE_ECONOMY_HOURS)

    def __init__(
        self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry, economy: EconomyControl
    ) -> None:
        super().__init__(coordinator)
        self._economy = economy
        self._attr_unique_id = f"{entry.entry_id}_disable_economy"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def available(self) -> bool:
        return (
            super().available
            and bool((self.coordinator.data or {}).get("connected"))
            and self._economy.settings is not None
        )

    @property
    def current_option(self) -> str | None:
        if self._economy.until is None:
            return "Follow schedule"
        if not self._economy.hours:
            return None  # Still waiting for confirmation of restoration.
        return next(
            key for key, hours in _DISABLE_ECONOMY_HOURS.items()
            if hours == self._economy.hours
        )

    @property
    def extra_state_attributes(self) -> dict:
        if self._economy.until is None:
            return {}
        return {
            "ends_at": self._economy.until.isoformat(),
            "restore_pending": not self._economy.hours,
        }

    async def async_select_option(self, option: str) -> None:
        await self._economy.async_set_hours(_DISABLE_ECONOMY_HOURS[option])


class ArcticSpaPump1Select(CoordinatorEntity[ArcticSpaCoordinator], SelectEntity):
    """Select entity controlling Pump 1 speed (off / low / high)."""

    _attr_has_entity_name = True
    _attr_name = "Pump 1"
    _attr_options = PUMP1_STATES

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_pump1"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def available(self) -> bool:
        # Spa locks pump1 to high during filter boost — disallow changes
        data = self.coordinator.data or {}
        return (
            super().available
            and data.get("connected", False)
            and data.get("filter_status") != "boost"
        )

    @property
    def current_option(self) -> str | None:
        value = (self.coordinator.data or {}).get("pump1")
        if isinstance(value, str) and value.lower() in PUMP1_STATES:
            return value.lower()
        return None

    async def async_select_option(self, option: str) -> None:
        try:
            await self.coordinator.client.set_pump("1", option)
        except ArcticSpaApiError as err:
            _LOGGER.error("Failed to set pump 1 to %s: %s", option, err)
            return
        self.hass.async_create_task(self.coordinator.async_request_refresh_delayed())


class ArcticSpaClRangeSelect(CoordinatorEntity[ArcticSpaCoordinator], SelectEntity):
    """Select entity for SpaBoy chlorine (ORP) target range: Low / Mid / High.

    Reads current preset from spaboy_orp_low (populated by settings/spaboy MQTT topic).
    Commands via set_spaboy_orp().  Presets confirmed from APK CL Range UI.
    """

    _attr_has_entity_name = True
    _attr_name = "CL Range"
    _attr_options = list(_CL_PRESETS)
    _attr_icon = "mdi:test-tube"

    def __init__(self, coordinator: ArcticSpaCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_cl_range"
        self._attr_device_info = device_info(entry, coordinator.capabilities)

    @property
    def current_option(self) -> str | None:
        orp_low = (self.coordinator.data or {}).get("spaboy_orp_low")
        return _ORP_LOW_TO_LEVEL.get(orp_low)

    async def async_select_option(self, option: str) -> None:
        orp_low, orp_high = _CL_PRESETS[option]
        try:
            await self.coordinator.client.set_spaboy_orp(orp_low, orp_high)
        except ArcticSpaApiError as err:
            _LOGGER.error("Failed to set CL range to %s: %s", option, err)
            return
        self.hass.async_create_task(self.coordinator.async_request_refresh_delayed())
