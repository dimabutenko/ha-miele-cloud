"""Miele Cloud: Miele 3rd party API with SSE push updates."""

from __future__ import annotations

from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_entry_oauth2_flow

from .api import MieleApi
from .const import CATALOG_LANGUAGES, CONF_LANGUAGE, CONF_MAPPI, DEFAULT_LANGUAGE, DOMAIN
from .coordinator import MieleConfigEntry, MieleCoordinator
from .mappi import MappiSource

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.EVENT, Platform.NUMBER,
             Platform.SELECT, Platform.SWITCH, Platform.TIME]


async def async_setup_entry(hass: HomeAssistant, entry: MieleConfigEntry) -> bool:
    try:
        implementation = (
            await config_entry_oauth2_flow.async_get_config_entry_implementation(hass, entry)
        )
    except config_entry_oauth2_flow.ImplementationUnavailableError as err:
        raise ConfigEntryNotReady("OAuth2 implementation unavailable") from err
    except ValueError as err:
        raise ConfigEntryAuthFailed("Application credentials are missing") from err

    language = entry.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE)
    catalog = language if language in CATALOG_LANGUAGES else None
    language = None if catalog else language  # the cloud is asked for English, the stream is English

    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
    coordinator = MieleCoordinator(hass, entry, MieleApi(hass, session, language), language, catalog)
    await coordinator.async_load()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(hass, coordinator.run_events(), f"{DOMAIN}_events")
    if CONF_MAPPI in entry.data:
        coordinator.mappi = MappiSource(
            hass, entry, language or DEFAULT_LANGUAGE, coordinator.app_changed
        )
        entry.async_create_background_task(
            hass, coordinator.mappi.run(set(coordinator.devices)), f"{DOMAIN}_mappi"
        )

    async def _flush(_: Event | None = None) -> None:
        await coordinator.async_save_now()

    # Persist `last_seen` and the active cycle when Home Assistant stops or the entry unloads.
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _flush))
    entry.async_on_unload(_flush)

    # Reload only when the settings change. The entry is updated on every token refresh too
    # (hourly); reloading then made all entities unavailable for a few seconds.
    def _settings(current: MieleConfigEntry) -> tuple[str, str | None]:
        return (
            current.options.get(CONF_LANGUAGE, DEFAULT_LANGUAGE),
            (current.data.get(CONF_MAPPI) or {}).get("login_id"),  # changes with every login
        )

    configured = _settings(entry)

    async def _options_updated(hass: HomeAssistant, updated: MieleConfigEntry) -> None:
        if _settings(updated) != configured:
            await hass.config_entries.async_reload(updated.entry_id)

    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MieleConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
