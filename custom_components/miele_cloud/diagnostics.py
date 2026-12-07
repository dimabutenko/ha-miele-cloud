"""Diagnostics: the raw answers of the Miele API for every device, to see what the cloud really
reports. Download: Settings > Devices & services > Miele Cloud > the three dots > Download
diagnostics (or GET /api/diagnostics/config_entry/<entry_id>). No tokens or network data are included,
and serial numbers and UUIDs are replaced."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .mappi_model import number, running_consumption, scrub

TO_REDACT = {"access_token", "refresh_token", "id_token", "token", "client_secret"}


def _mappi(coordinator: MieleCoordinator, serials: dict[str, str]) -> dict[str, Any] | None:
    source = coordinator.mappi
    if source is None:
        return None
    return {
        "auth_failed": source.auth_failed,
        "appliances": {
            serials.get(serial, "<serial>"): {
                "connected": appliance.connected,
                "last_event_at": appliance.last_event_at and appliance.last_event_at.isoformat(),
                "last_error": appliance.last_error,
                "consumption": appliance.consumption,
                "tree": appliance.tree.data,  # network data was removed when it arrived
            }
            for serial, appliance in source.appliances.items()
        },
    }

def _sources(dev: MieleDevice) -> dict[str, Any]:
    """Values both APIs deliver: what each says and which one is used."""
    app_running = running_consumption(dev.app) if dev.app else {}
    pairs = {
        "current_energy": (dev.public_running("currentEnergyConsumption"), app_running.get("energy_kwh")),
        "current_water": (dev.public_running("currentWaterConsumption"), app_running.get("water_l")),
    }
    for n in (1, 2):
        pairs[f"twindos_{n}_level"] = (
            dev.filling.get(f"twinDosContainer{n}FillingLevel"),
            number(dev.app.settings, 479 + n) if dev.app else None,
        )
    result = {}
    for key, (public, app) in pairs.items():
        # consumption: the public API first; fill levels: the app API first
        order = (("public", public), ("app", app)) if key.startswith("current") else (("app", app), ("public", public))
        chosen = next((name for name, value in order if value is not None), None)
        result[key] = {"public": public, "app": app, "chosen": chosen}
    return result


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
    serials = {fab: f"<serial {n}>" for n, fab in enumerate(coordinator.devices, 1)}
    result = {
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
        "app_api": _mappi(coordinator, serials),
        "sources": {fab: _sources(dev) for fab, dev in coordinator.devices.items()},
    }
    return scrub(result, serials)
