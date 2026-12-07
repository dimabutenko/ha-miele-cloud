"""Diagnostics: what the Miele app API reports for every appliance and what was made of it.
Download: Settings > Devices & services > Miele Cloud > the three dots > Download diagnostics.
No tokens or network data are included, and serial numbers and UUIDs are replaced."""

from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.core import HomeAssistant

from .coordinator import MieleConfigEntry, MieleDevice
from .mappi_model import scrub


def _device(dev: MieleDevice, coordinator) -> dict[str, Any]:
    appliance = coordinator.mappi.appliances.get(dev.fab)
    return {
        "listed": {
            **dataclasses.asdict(dev.listed),
            "serial": dev.fab,
            "appliance_id": "<uuid>",
        },
        "state": dataclasses.asdict(dev.state),
        "offsets": dev.offsets,
        "readings": dev.readings,
        "watch": dev.watcher.to_dict(),
        "tracker": dev.tracker.to_dict(),
        "stream": appliance and {
            "connected": appliance.connected,
            "last_event_at": appliance.last_event_at and appliance.last_event_at.isoformat(),
            "last_error": appliance.last_error,
            "consumption": appliance.consumption,
            "tree": appliance.tree.data,  # network data was removed when it arrived
        },
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MieleConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    serials = {fab: f"<serial {n}>" for n, fab in enumerate(coordinator.devices, 1)}
    result = {
        "entry": {"title": entry.title, "options": dict(entry.options), "data_keys": sorted(entry.data)},
        "auth_failed": coordinator.mappi.auth_failed,
        "list_polled": coordinator.mappi.list_polled,
        "devices": {fab: _device(dev, coordinator) for fab, dev in coordinator.devices.items()},
    }
    return scrub(result, serials)
