"""Data coordinator: appliance state pushed by the app API and persisted cycle history."""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import DEFAULT_LANGUAGE, DOMAIN, EVENT_UNKNOWN_ID, KNOWN_PHASE_IDS, KNOWN_PROGRAM_IDS
from .model import Announced, CycleTracker, DeviceState, phase_in_cycle
from .mappi import MappiSource
from .mappi_model import (
    CATALOG,
    ApplianceState,
    Listed,
    catalog_name,
    cycle_statistics,
    public_state,
    running_consumption,
)
from .statistics_import import async_import_statistics

_LOGGER = logging.getLogger(__name__)

type MieleConfigEntry = ConfigEntry[MieleCoordinator]

STORE_VERSION = 1
SAVE_DELAY_SECONDS = 30
# Consumption grows every few seconds while a program runs: do not rewrite statistics or push back the
# delayed save that often.
WRITE_INTERVAL = timedelta(seconds=60)


@dataclass
class MieleDevice:
    fab: str
    listed: Listed
    tracker: CycleTracker
    state: DeviceState = field(default_factory=DeviceState)
    # Initial values typed in by the user (what the appliance had already counted when the
    # integration was set up): runtime_h, energy_kwh, water_l.
    offsets: dict[str, float] = field(default_factory=dict)
    # What the user typed in (the appliance's own figure at that moment), shown by the number entity.
    readings: dict[str, float] = field(default_factory=dict)
    watcher: Announced = field(default_factory=Announced)
    # `program_key` of the recorded cycles by program id: they stay as they were.
    program_keys: dict[int, str] = field(default_factory=dict)
    # What the appliance stream says, None while there is nothing recent from it.
    app: ApplianceState | None = None
    catalog: str | None = None  # language of the integration's own names
    app_consumption: Any = None
    imported_at: datetime | None = None
    saved_at: datetime | None = None
    unsaved: bool = False

    @property
    def type_raw(self) -> int | None:
        return self.listed.type_raw

    @property
    def type_name(self) -> str:
        return self.listed.type_name or "Appliance"

    @property
    def tech_type(self) -> str | None:
        return self.listed.tech_type

    @property
    def name(self) -> str:
        return (
            self.listed.name
            or catalog_name("appliance", self.type_raw, self.catalog)
            or self.type_name
        )


class MieleCoordinator(DataUpdateCoordinator[dict[str, MieleDevice]]):
    config_entry: MieleConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: MieleConfigEntry, language: str
    ) -> None:
        """`language` is the one of the options."""
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.catalog = language if language in CATALOG else None  # own names, if there are any
        self.language = None if self.catalog else language  # else Miele's names in this language
        self.devices: dict[str, MieleDevice] = {}
        self.mappi = MappiSource(
            hass, entry, self.language or DEFAULT_LANGUAGE,
            self.app_changed, self.heartbeat, self.list_changed,
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._saved: dict[str, Any] = {}
        self._saved_offsets: dict[str, dict[str, float]] = {}
        self._saved_readings: dict[str, dict[str, float]] = {}
        self._event_callbacks: dict[str, list[Callable[[str, dict[str, Any]], None]]] = {}

    async def async_start(self) -> None:
        """The stored data and the appliances of the account (the streams are started later)."""
        await self.async_load()
        for listed in (await self.mappi.async_load_list()).values():
            self._add_device(listed)

    def _add_device(self, listed: Listed) -> None:
        fab = listed.serial
        saved = self._saved.get(fab) or {}
        tracker = CycleTracker(saved.get("tracker"))
        self.devices[fab] = MieleDevice(
            fab=fab,
            listed=listed,
            tracker=tracker,
            offsets=dict(self._saved_offsets.get(fab) or {}),
            readings=dict(self._saved_readings.get(fab) or {}),
            watcher=Announced(saved.get("watch")),
            program_keys={
                r["program_id"]: r["program_key"]
                for r in tracker.finished
                if r.get("program_id") and r.get("program_key")
            },
            catalog=self.catalog,
        )

    # ------------------------------------------------- events and statistics
    def register_event_callback(
        self, fab: str, callback_: Callable[[str, dict[str, Any]], None]
    ) -> Callable[[], None]:
        self._event_callbacks.setdefault(fab, []).append(callback_)

        def _remove() -> None:
            self._event_callbacks[fab].remove(callback_)

        return _remove

    # ------------------------------------------------------------------- source
    def _take(self, dev: MieleDevice, now: datetime) -> bool:
        """Take over what the source has. True when it is live (the stream is connected)."""
        appliance = self.mappi.appliances.get(dev.fab)
        usable = (
            appliance is not None
            and appliance.state is not None
            and not self.mappi.auth_failed
            and appliance.fresh(now)
        )
        dev.app = appliance.state if usable else None
        dev.app_consumption = appliance.consumption if usable else None
        return usable and appliance.connected

    def app_changed(self, fab: str) -> None:
        """Something new from the appliance stream (or the list)."""
        dev = self.devices.get(fab)
        if dev is None:
            return
        now = dt_util.utcnow()
        # Only a live stream is tracked: an old tree may still describe the previous cycle.
        if self._take(dev, now):
            self._apply(dev, now)
        self._after_tracker(dev)
        self.async_update_listeners()

    def _apply(self, dev: MieleDevice, now: datetime) -> None:
        state = DeviceState(
            **public_state(dev.app, dev.listed, self.catalog, dt_util.as_local(now))
        )
        if key := dev.program_keys.get(state.program_id):
            state = dataclasses.replace(state, program_key=key)
        dev.state = state
        status_changed = False
        if state.status_raw is not None:
            status_changed = state.status_raw != dev.tracker.last_status
            dev.unsaved |= dev.tracker.update(state, now)
        dev.unsaved |= dev.tracker.count_running(running_consumption(dev.app), now)
        dev.unsaved |= dev.tracker.count_statistics(cycle_statistics(dev.app), now)
        self._maybe_save(dev, now, force=status_changed)
        self._check_ids(dev, state)

    def heartbeat(self, fab: str) -> None:
        """We are listening: an idle appliance sends no changes for hours."""
        if dev := self.devices.get(fab):
            dev.tracker.touch(dt_util.utcnow())

    def list_changed(self) -> None:
        for fab, listed in self.mappi.listing.appliances().items():
            if fab in self.devices:
                self.devices[fab].listed = listed
                self.app_changed(fab)
            else:
                self._add_device(listed)
                self.async_update_listeners()

    @callback
    def tick(self, _now: datetime | None = None) -> None:
        """Values that depend on the time, and sources that went quiet."""
        now = dt_util.utcnow()
        for dev in self.devices.values():
            self._take(dev, now)
            self._maybe_save(dev, now)
        self.async_update_listeners()

    def _maybe_save(self, dev: MieleDevice, now: datetime, *, force: bool = False) -> None:
        if not dev.unsaved:
            return
        if force or dev.saved_at is None or now - dev.saved_at >= WRITE_INTERVAL:
            dev.unsaved = False
            dev.saved_at = now
            self._save_soon()

    def _after_tracker(self, dev: MieleDevice, *, force: bool = False) -> None:
        """Hand out the cycle events and write the statistics after the tracker changed."""
        events = dev.tracker.pop_events()
        if any(event_type == "cycle_finished" for event_type, _ in events):
            self.mappi.cycle_ended(dev.fab)  # the consumption figures
        for event_type, payload in events:
            for callback_ in list(self._event_callbacks.get(dev.fab, ())):
                callback_(event_type, payload)
        now = dt_util.utcnow()
        due = force or events or dev.imported_at is None or now - dev.imported_at >= WRITE_INTERVAL
        if dev.tracker.ledger_dirty and due:
            dev.imported_at = now
            dev.tracker.ledger_dirty = False
            async_import_statistics(
                self.hass, dev.fab, dev.name, dev.tracker.ledger, dev.offsets,
                CATALOG.get(self.catalog or "", {}).get("statistic"),
            )
            self._save_soon()

    def set_offset(self, fab: str, key: str, value: float) -> None:
        """The user typed in what the appliance shows now. The offset is that reading minus what
        has been counted so far, so the total equals the reading from now on."""
        dev = self.devices.get(fab)
        if dev is None:
            return
        dev.readings[key] = round(float(value), 3)
        dev.offsets[key] = round(float(value) - dev.tracker.counted(key), 3)
        dev.tracker.ledger_dirty = True
        self._after_tracker(dev, force=True)
        self.async_update_listeners()

    def program_label(self, program_id: int | None, fallback: str | None) -> str | None:
        return catalog_name("program", program_id, self.catalog) or fallback

    def _check_ids(self, dev: MieleDevice, state: DeviceState) -> None:
        """Tell once when a program or a phase has an id nobody has named yet."""
        for kind, ident, name, known in (
            ("program", state.program_id, state.program, KNOWN_PROGRAM_IDS),
            ("phase", state.phase_raw, state.phase, KNOWN_PHASE_IDS),
        ):
            if not ident or ident in known:
                continue
            if kind == "phase" and not phase_in_cycle(state.status_raw):
                continue  # a waiting state, not a step: do not burn the one-time announcement
            if not dev.watcher.announce(f"unknown.{kind}.{ident}"):
                continue
            self._save_soon()
            self.hass.bus.async_fire(
                EVENT_UNKNOWN_ID,
                {
                    "device": dev.name,
                    "serial": dev.fab,
                    "type": dev.type_name,
                    "model": dev.tech_type,
                    "kind": kind,
                    "id": ident,
                    "name": name,
                },
            )

    # ----------------------------------------------------------------- storage
    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self._saved = data.get("devices") or {}
        self._saved_offsets = data.get("offsets") or {}
        self._saved_readings = data.get("readings") or {}

    def _dump(self) -> dict[str, Any]:
        devices = dict(self._saved)
        offsets = dict(self._saved_offsets)
        readings = dict(self._saved_readings)
        for fab, dev in self.devices.items():
            devices[fab] = {"tracker": dev.tracker.to_dict(), "watch": dev.watcher.to_dict()}
            offsets[fab] = dev.offsets
            readings[fab] = dev.readings
        return {"devices": devices, "offsets": offsets, "readings": readings}

    def _save_soon(self) -> None:
        self._store.async_delay_save(self._dump, SAVE_DELAY_SECONDS)

    async def async_save_now(self) -> None:
        """Flush (called on unload / shutdown so `last_seen` is as fresh as possible)."""
        await self._store.async_save(self._dump())
