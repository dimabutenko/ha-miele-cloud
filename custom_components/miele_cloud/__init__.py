"""Miele Cloud: Miele appliances through the API of the Miele app, with push updates."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval

from .const import CONF_LANGUAGE, CONF_MAPPI, DEFAULT_LANGUAGE, DOMAIN
from .coordinator import MieleConfigEntry, MieleCoordinator
from .mappi_api import MappiAuthError, MappiError
from .mappi_model import PatchError

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.EVENT, Platform.NUMBER,
             Platform.SELECT, Platform.SWITCH, Platform.TIME]

TICK = timedelta(seconds=60)


async def async_migrate_entry(hass: HomeAssistant, entry: MieleConfigEntry) -> bool:
    """1.1 -> 1.2: the 3rd party API is gone, its token with it. The entry, and so the stored
    cycles, totals and entities, stays; without an app login it asks for one."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        data = {k: v for k, v in entry.data.items() if k not in ("auth_implementation", "token")}
        hass.config_entries.async_update_entry(entry, data=data, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MieleConfigEntry) -> bool:
    ir.async_delete_issue(hass, DOMAIN, "mappi_login")  # of versions with the login as an option
    if CONF_MAPPI not in entry.data:
        raise ConfigEntryAuthFailed("Log in with the Miele account")

    coordinator = MieleCoordinator(hass, entry, entry.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE))
    try:
        await coordinator.async_start()
    except MappiAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except (MappiError, PatchError) as err:
        raise ConfigEntryNotReady(str(err)) from err
    if not coordinator.devices:
        raise ConfigEntryNotReady("The account lists no appliances")
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.mappi.start()
    entry.async_on_unload(async_track_time_interval(hass, coordinator.tick, TICK))

    async def _flush(_: Event | None = None) -> None:
        await coordinator.async_save_now()

    # Persist `last_seen` and the active cycle when Home Assistant stops or the entry unloads.
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _flush))
    entry.async_on_unload(_flush)

    # Reload only when the options change: the entry is updated on every token refresh too.
    language = entry.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)

    async def _options_updated(hass: HomeAssistant, updated: MieleConfigEntry) -> None:
        if updated.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE) != language:
            await hass.config_entries.async_reload(updated.entry_id)

    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MieleConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
