"""Coordinator for the station's operating mode (TOU, Sigen AI, ...)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SigenApiError, SigenAuthError, SigenClient
from .const import DOMAIN, MODE_CUSTOM_PROFILE, UPDATE_INTERVAL_SECONDS

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModeOption:
    label: str
    mode: int
    profile_id: int  # -1 for built-in modes


def parse_modes(data: dict[str, Any]) -> list[ModeOption]:
    """Flatten built-in modes and custom energy profiles into one option list."""
    options: list[ModeOption] = []
    for item in data.get("defaultWorkingModes") or []:
        try:
            options.append(ModeOption(str(item["label"]), int(item["value"]), -1))
        except (KeyError, TypeError, ValueError):
            _LOGGER.debug("skipping unparseable mode %r", item)
    for item in data.get("energyProfileItems") or []:
        try:
            options.append(
                ModeOption(str(item["name"]), MODE_CUSTOM_PROFILE, int(item["profileId"]))
            )
        except (KeyError, TypeError, ValueError):
            _LOGGER.debug("skipping unparseable profile %r", item)
    # Labels are the select's options, so they must be unique.
    seen: set[str] = set()
    unique = []
    for opt in options:
        label = opt.label if opt.label not in seen else f"{opt.label} ({opt.profile_id})"
        seen.add(label)
        unique.append(ModeOption(label, opt.mode, opt.profile_id))
    return unique


class SigenModeCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the current mode; `options` is loaded once at setup."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: SigenClient,
        options: list[ModeOption],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_mode",
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
            config_entry=entry,
        )
        self.client = client
        self.options = options

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await self.client.async_get_current_mode()
        except SigenAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SigenApiError as err:
            raise UpdateFailed(str(err)) from err

    def current(self) -> ModeOption | None:
        if not self.data:
            return None
        mode = self.data.get("currentMode")
        profile = self.data.get("currentProfileId")
        for opt in self.options:
            if opt.mode == mode and (mode != MODE_CUSTOM_PROFILE or opt.profile_id == profile):
                return opt
        return None

    async def async_select(self, label: str) -> None:
        opt = next((o for o in self.options if o.label == label), None)
        if opt is None:
            raise HomeAssistantError(f"unknown mode {label!r}")
        try:
            await self.client.async_set_mode(opt.mode, opt.profile_id)
        except (SigenApiError, SigenAuthError) as err:
            raise HomeAssistantError(f"failed to set mode {label}: {err}") from err
        _LOGGER.debug("mode -> %s (%s/%s)", label, opt.mode, opt.profile_id)
        # No immediate re-read: the cloud throttles each endpoint to about one
        # request per 5 minutes, so the next scheduled poll reconciles.
        self.async_set_updated_data(
            {**(self.data or {}), "currentMode": opt.mode, "currentProfileId": opt.profile_id}
        )
