"""Operating mode select (TOU, Sigen AI, max self-consumption, ...)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SigenScheduleCoordinator
from .mode import SigenModeCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: SigenScheduleCoordinator = entry.runtime_data
    if coordinator.mode_coordinator is not None:
        async_add_entities([SigenModeSelect(coordinator.mode_coordinator)])


class SigenModeSelect(CoordinatorEntity[SigenModeCoordinator], SelectEntity):
    """The station's operating mode, as set in the mySigen app."""

    _attr_has_entity_name = True
    _attr_name = "Operating mode"
    _attr_icon = "mdi:home-battery"

    def __init__(self, coordinator: SigenModeCoordinator) -> None:
        super().__init__(coordinator)
        station_id = coordinator.client.station_id
        self._attr_unique_id = f"{station_id}_operating_mode"
        self._attr_options = [opt.label for opt in coordinator.options]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(station_id))},
            name=coordinator.client.station_name or "Sigenergy",
            manufacturer="Sigenergy",
            model="Time-of-use schedule",
        )

    @property
    def current_option(self) -> str | None:
        opt = self.coordinator.current()
        return opt.label if opt else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "mode_value": data.get("currentMode"),
            "profile_id": data.get("currentProfileId"),
        }

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_select(option)
