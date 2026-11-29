"""Diagnostics: the raw answers of the Miele API for every device, to see what the cloud really
reports. Download: Settings > Devices & services > Miele Cloud > the three dots > Download
diagnostics (or GET /api/diagnostics/config_entry/<entry_id>). Nothing secret is included."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import MieleConfigEntry

TO_REDACT = {"access_token", "refresh_token", "id_token", "token", "client_secret"}

# Everything the API offers for an appliance (the ones that do not apply answer 4xx, which is
# the interesting part too).
DEVICE_ENDPOINTS = (
    "",
    "/ident",
    "/state",
    "/actions",
    "/programs",
    "/lastUsedPrograms",
    "/lastUsedPrograms?calculateEnergyMonitoring=true",
    "/fillingLevels",
    "/failureDetails",
)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MieleConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    paths = ["/devices", "/short/devices", "/devices/fillingLevels"]
    for fab in coordinator.devices:
        paths += [f"/devices/{fab}{ep}" for ep in DEVICE_ENDPOINTS]

    sem = asyncio.Semaphore(4)

    async def probe(path: str) -> tuple[str, dict[str, Any]]:
        async with sem:
            return path, await coordinator.api.probe(path)

    probes = dict(await asyncio.gather(*(probe(p) for p in paths)))
    return {
        "entry": async_redact_data(
            {"title": entry.title, "options": dict(entry.options), "data_keys": sorted(entry.data)},
            TO_REDACT,
        ),
        "language": coordinator.language,
        "api": probes,
        "devices": {
            fab: {
                "offsets": dev.offsets,
                "readings": dev.readings,
                "actions": dev.actions,
                "filling": dev.filling,
                "failure": dev.failure,
                "watch": dev.watcher.to_dict(),
                "eco_at_cycle_start": dev.eco_start_log,
                "tracker": dev.tracker.to_dict(),
            }
            for fab, dev in coordinator.devices.items()
        },
    }
