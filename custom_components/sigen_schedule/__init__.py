"""The Sigenergy Schedule integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    SigenApiError,
    SigenAuthError,
    SigenClient,
    SigenMfaRequired,
    new_user_device_id,
)
from .const import CONF_MFA, CONF_REGION, CONF_TOKENS, CONF_USER_DEVICE_ID
from .coordinator import SigenScheduleCoordinator
from .mode import SigenModeCoordinator, parse_modes

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.NUMBER, Platform.SELECT, Platform.SENSOR]

type SigenConfigEntry = ConfigEntry[SigenScheduleCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: SigenConfigEntry) -> bool:
    """Set up Sigenergy Schedule from a config entry."""
    if CONF_USER_DEVICE_ID not in entry.data:
        # Entries from before 0.3.0 used a new id on every start.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_USER_DEVICE_ID: new_user_device_id()}
        )

    @callback
    def save_tokens(tokens: dict[str, Any]) -> None:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_TOKENS: tokens}
        )

    client = SigenClient(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data[CONF_REGION],
        user_device_id=entry.data[CONF_USER_DEVICE_ID],
        tokens=entry.data.get(CONF_TOKENS),
        password_login=not entry.data.get(CONF_MFA, False),
        on_tokens=save_tokens,
    )

    try:
        await client.async_fetch_station()
    except SigenMfaRequired as err:
        # Remember it, so later restarts don't each email a code.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MFA: True}
        )
        raise ConfigEntryAuthFailed(str(err)) from err
    except SigenAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except SigenApiError as err:
        raise ConfigEntryNotReady(str(err)) from err

    coordinator = SigenScheduleCoordinator(hass, entry, client)
    # Entities are built from the periods that exist, so the first load has to
    # succeed before we forward to the platforms.
    await coordinator.async_config_entry_first_refresh()

    # The operating mode is optional: if its endpoints fail, the schedule
    # entities still load and only the mode select is missing.
    try:
        options = parse_modes(await client.async_get_modes())
        if not options:
            raise SigenApiError("no modes returned")
        mode_coordinator = SigenModeCoordinator(hass, entry, client, options)
        await mode_coordinator.async_refresh()
        coordinator.mode_coordinator = mode_coordinator
    except Exception as err:  # noqa: BLE001 - network/JSON errors too; never block the schedule
        _LOGGER.warning("operating mode unavailable, skipping its select: %s", err)

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SigenConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
