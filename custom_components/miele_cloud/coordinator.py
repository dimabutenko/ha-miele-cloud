"""Data coordinator: SSE push, a slow fallback poll and persisted cycle history."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass, field
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import MieleApi, MieleApiError, MieleAuthError
from .const import (
    DOMAIN,
    EVENT_NEW_DATA,
    EVENT_UNKNOWN_ID,
    KNOWN_PHASE_IDS,
    KNOWN_PROGRAM_IDS,
    LAST_USED_DELAY_SECONDS,
    LAST_USED_REFRESH_MINUTES,
    LAST_USED_TYPES,
    POLL_GRACE_MINUTES,
    POLL_INTERVAL_MINUTES,
    SPIN_TYPES,
)
from .model import (
    ApiWatcher,
    CycleTracker,
    DeviceState,
    learn_names,
    phase_in_cycle,
    parse_failure,
    parse_last_used,
    parse_state,
    watch_values,
)
from .mappi import MappiSource
from .mappi_model import CATALOG, ApplianceState, catalog_name, cycle_statistics, running_consumption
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
    ident: dict[str, Any]
    state: DeviceState
    tracker: CycleTracker
    actions: dict[str, Any] = field(default_factory=dict)
    # Initial values typed in by the user (what the appliance had already counted when the
    # integration was set up): runtime_h, energy_kwh, water_l.
    offsets: dict[str, float] = field(default_factory=dict)
    # What the user typed in (the appliance's own figure at that moment), shown by the number entity.
    readings: dict[str, float] = field(default_factory=dict)
    # Raw answers kept to show what the cloud reports: TwinDos and other fill levels, and the
    # details of a failure while the appliance reports one.
    filling: dict[str, Any] = field(default_factory=dict)
    failure: dict[str, Any] | None = None
    watcher: ApiWatcher = field(default_factory=ApiWatcher)
    last_used_at: datetime | None = None
    # The second source (app API), None while there is nothing recent from it.
    app: ApplianceState | None = None
    catalog: str | None = None  # language of the integration's own names
    app_consumption: Any = None
    imported_at: datetime | None = None
    saved_running_at: datetime | None = None
    # The figures `ecoFeedback` carried when the current cycle was first seen (see `_eco`).
    eco_start: dict[str, Any] = field(default_factory=dict)
    # What it was for the last cycles (program, figures), shown in the diagnostics.
    eco_start_log: list[dict[str, Any]] = field(default_factory=list)
    updated_at: datetime = field(default_factory=dt_util.utcnow)

    @property
    def type_raw(self) -> int | None:
        return (self.ident.get("type") or {}).get("value_raw")

    @property
    def type_name(self) -> str:
        return (self.ident.get("type") or {}).get("value_localized") or "Appliance"

    @property
    def tech_type(self) -> str | None:
        return (self.ident.get("deviceIdentLabel") or {}).get("techType")

    @property
    def name(self) -> str:
        return (
            self.ident.get("deviceName")
            or catalog_name("appliance", self.type_raw, self.catalog)
            or self.type_name
        )

    def public_running(self, key: str) -> float | None:
        part = (self.state.eco or {}).get(key)
        value = part.get("value") if isinstance(part, dict) else None
        return value if isinstance(value, (int, float)) else None

    def running_consumption(self, *, with_app: bool = True) -> dict[str, float | None]:
        """What the running program has used so far: the public API first, the app API else."""
        app = running_consumption(self.app) if with_app and self.app else {}
        result = {}
        for metric, key in (("energy_kwh", "currentEnergyConsumption"), ("water_l", "currentWaterConsumption")):
            public = self.public_running(key)
            result[metric] = public if public is not None else app.get(metric)
        return result


class MieleCoordinator(DataUpdateCoordinator[dict[str, MieleDevice]]):
    config_entry: MieleConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: MieleConfigEntry,
        api: MieleApi,
        language: str | None,
        catalog: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(minutes=POLL_INTERVAL_MINUTES),
        )
        self.api = api
        self.mappi: MappiSource | None = None  # set up only after a login of the app API
        self.language = language  # None = English (what the stream delivers)
        self.catalog = catalog  # language of the integration's own names, if it has them
        self.devices: dict[str, MieleDevice] = {}
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._saved: dict[str, Any] = {}
        self._saved_offsets: dict[str, dict[str, float]] = {}
        self._saved_readings: dict[str, dict[str, float]] = {}
        self._names: dict[str, dict[int, str]] = {"program": {}, "phase": {}}
        self._name_attempts: set[tuple[str, int]] = set()
        self._name_tasks: dict[str, asyncio.Task] = {}
        self._consent_warned = False
        self._last_poll_ok: datetime | None = None
        self._last_used_tasks: dict[str, asyncio.Task] = {}
        self._event_callbacks: dict[str, list[Callable[[str, dict[str, Any]], None]]] = {}

    # ------------------------------------------------- events and statistics
    def register_event_callback(
        self, fab: str, callback: Callable[[str, dict[str, Any]], None]
    ) -> Callable[[], None]:
        self._event_callbacks.setdefault(fab, []).append(callback)

        def _remove() -> None:
            self._event_callbacks[fab].remove(callback)

        return _remove

    # ------------------------------------------------------------ second source
    def app_changed(self, fab: str) -> None:
        """Something new from the app API."""
        dev = self.devices.get(fab)
        if dev is None:
            return
        now = dt_util.utcnow()
        if self._count(dev, now):
            if dev.saved_running_at is None or now - dev.saved_running_at >= WRITE_INTERVAL:
                dev.saved_running_at = now
                self._save_soon()
        self._after_tracker(dev)
        self.async_update_listeners()  # not async_set_updated_data: that would postpone the poll

    def _count(self, dev: MieleDevice, now: datetime) -> bool:
        """Take over the second source and count consumption. True when the tracker changed."""
        appliance = self.mappi.appliances.get(dev.fab) if self.mappi else None
        usable = appliance is not None and not self.mappi.auth_failed and appliance.fresh(now)
        dev.app = appliance.state if usable else None
        dev.app_consumption = appliance.consumption if usable else None
        # Only a live stream is counted: an old tree may still describe the previous cycle.
        live = usable and appliance.connected
        changed = dev.tracker.count_running(dev.running_consumption(with_app=live), now)
        if live and dev.app:
            changed |= dev.tracker.count_statistics(cycle_statistics(dev.app), now)
        return changed

    def _after_tracker(self, dev: MieleDevice, *, force: bool = False) -> None:
        """Hand out the cycle events and write the statistics after the tracker changed."""
        events = dev.tracker.pop_events()
        if self.mappi and any(event_type == "cycle_finished" for event_type, _ in events):
            self.mappi.cycle_ended(dev.fab)
        for event_type, payload in events:
            for callback in list(self._event_callbacks.get(dev.fab, ())):
                callback(event_type, payload)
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
        has been counted so far (including the cycles the cloud remembered at setup, which the
        appliance's figure already contains), so the total equals the reading from now on."""
        dev = self.devices.get(fab)
        if dev is None:
            return
        dev.readings[key] = round(float(value), 3)
        dev.offsets[key] = round(float(value) - dev.tracker.counted(key), 3)
        dev.tracker.ledger_dirty = True
        self._after_tracker(dev, force=True)
        self.async_set_updated_data(self.devices)

    # ----------------------------------------------------------------- storage
    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self._saved = data.get("devices") or {}
        self._saved_offsets = data.get("offsets") or {}
        self._saved_readings = data.get("readings") or {}
        if data.get("language") == self.language:
            for kind in ("program", "phase"):
                self._names[kind] = {
                    int(k): v for k, v in ((data.get("names") or {}).get(kind) or {}).items()
                }

    def _dump(self) -> dict[str, Any]:
        devices = dict(self._saved)
        for fab, dev in self.devices.items():
            devices[fab] = {"tracker": dev.tracker.to_dict(), "watch": dev.watcher.to_dict()}
        offsets = dict(self._saved_offsets)
        readings = dict(self._saved_readings)
        for fab, dev in self.devices.items():
            offsets[fab] = dev.offsets
            readings[fab] = dev.readings
        return {
            "language": self.language,
            "names": {k: {str(i): n for i, n in v.items()} for k, v in self._names.items()},
            "devices": devices,
            "offsets": offsets,
            "readings": readings,
        }

    def _save_soon(self) -> None:
        self._store.async_delay_save(self._dump, SAVE_DELAY_SECONDS)

    async def async_save_now(self) -> None:
        """Flush (called on unload / shutdown so `last_seen` is as fresh as possible)."""
        await self._store.async_save(self._dump())

    # ----------------------------------------------------------------- polling
    async def _async_update_data(self) -> dict[str, MieleDevice]:
        try:
            raw = await self.api.get_devices()
        except MieleAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (MieleApiError, TimeoutError, aiohttp.ClientError) as err:
            # The cloud answers 502 or times out now and then. Keep the last values for a while
            # instead of turning every entity unavailable (the SSE stream may still be fresh).
            now = dt_util.utcnow()
            if (
                self.devices
                and self._last_poll_ok is not None
                and now - self._last_poll_ok < timedelta(minutes=POLL_GRACE_MINUTES)
            ):
                _LOGGER.debug("Poll failed, keeping the last values: %r", err)
                return self.devices
            raise UpdateFailed(f"{err!r}") from err
        self._apply_devices(raw, notify=False, localized=True)
        self._last_poll_ok = dt_util.utcnow()

        # The rest is optional: a failure here must not make the entities unavailable.
        for fab, dev in list(self.devices.items()):
            try:
                dev.actions = await self.api.get_actions(fab)
                if dev.type_raw in SPIN_TYPES:
                    dev.filling = await self.api.get_filling_levels(fab) or {}
                    self._watch(dev, "filling", {f"filling.{k}": v for k, v in dev.filling.items()})
            except MieleAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except (MieleApiError, TimeoutError, aiohttp.ClientError) as err:
                _LOGGER.debug("actions / filling levels for %s: %r", fab, err)
        try:
            await self._refresh_last_used(stale_only=True)
        except MieleAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("last used programs: %r", err)
        return self.devices

    # --------------------------------------------------------------------- SSE
    async def run_events(self) -> None:
        """Consume the event stream forever (run as a background task)."""
        backoff = 5
        while True:
            try:
                async for event, data in self.api.stream_events():
                    backoff = 5
                    self._handle_event(event, data)
                continue  # planned recycle or server close: reconnect at once
            except asyncio.CancelledError:
                raise
            except MieleAuthError:
                _LOGGER.error("Miele authorization failed, starting reauth")
                self.config_entry.async_start_reauth(self.hass)
                return
            except Exception as err:  # noqa: BLE001 - keep the stream alive
                _LOGGER.warning("Miele event stream dropped: %s (retry in %ss)", err, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    def _heartbeat(self) -> None:
        now = dt_util.utcnow()
        for dev in self.devices.values():
            dev.tracker.touch(now)

    def _handle_event(self, event: str, data: Any) -> None:
        self._heartbeat()  # ping or data: we were listening
        if not isinstance(data, dict):
            return
        if event == "devices":
            self._apply_devices(data, notify=True, localized=False)
        elif event == "actions":
            for fab, actions in data.items():
                if fab in self.devices and isinstance(actions, dict):
                    self.devices[fab].actions = actions
            self.async_set_updated_data(self.devices)

    # ------------------------------------------------------------------- merge
    def _apply_devices(self, raw: dict[str, Any], *, notify: bool, localized: bool) -> None:
        now = dt_util.utcnow()
        dirty = False
        for fab, value in raw.items():
            if not isinstance(value, dict):
                continue
            if localized and self.language:
                self._learn(value.get("state"))
            state = self._localize(fab, parse_state(value.get("state")))
            dev = self.devices.get(fab)
            if dev is None:
                dev = MieleDevice(
                    fab=fab,
                    ident=value.get("ident") or {},
                    state=state,
                    tracker=CycleTracker((self._saved.get(fab) or {}).get("tracker")),
                    offsets=dict(self._saved_offsets.get(fab) or {}),
                    readings=dict(self._saved_readings.get(fab) or {}),
                    watcher=ApiWatcher((self._saved.get(fab) or {}).get("watch")),
                    catalog=self.catalog,
                )
                self.devices[fab] = dev
            else:
                if value.get("ident"):
                    dev.ident = value["ident"]
                was_running = dev.state.status_raw == 5
                dev.state = state
                if was_running and state.status_raw != 5 and dev.type_raw in LAST_USED_TYPES:
                    self._schedule_last_used(fab)
                    if self.mappi:
                        self.mappi.cycle_ended(fab)  # the consumption figures of the app API
            dev.updated_at = now
            dev.tracker.touch(now)
            dirty |= dev.tracker.update(state, now)
            dirty |= self._count(dev, now)
            self._after_tracker(dev)
            self._watch(dev, "state", watch_values(value.get("state")))
            self._check_ids(dev, state)
            if not state.failure:
                dev.failure = None
            elif dev.failure is None:
                self._schedule_failure(fab)
        if dirty:
            self._save_soon()
        if notify:
            self.async_set_updated_data(self.devices)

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

    # ------------------------------------------------ what the API starts to report
    def _watch(self, dev: MieleDevice, group: str, values: dict[str, Any]) -> None:
        """Tell the user when a field that was always empty carries data for the first time.

        It is an event (`miele_cloud_new_data`), not a notification: what to do with it (a message
        to a chat, a persistent notification, ...) is up to an automation."""
        new = dev.watcher.observe(group, values)
        if not new:
            return
        self._save_soon()
        for path, value in new:
            self.hass.bus.async_fire(
                EVENT_NEW_DATA,
                {
                    "device": dev.name,
                    "serial": dev.fab,
                    "type": dev.type_name,
                    "model": dev.tech_type,
                    "field": path,
                    "value": value,
                },
            )

    def _schedule_failure(self, fab: str) -> None:
        async def _fetch() -> None:
            dev = self.devices.get(fab)
            if dev is None:
                return
            try:
                dev.failure = parse_failure(await self.api.get_failure_details(fab))
            except (MieleApiError, MieleAuthError, TimeoutError, aiohttp.ClientError) as err:
                _LOGGER.debug("failureDetails for %s: %r", fab, err)
                return
            self._watch(dev, "failure", {"failureDetails": dev.failure})
            self.async_set_updated_data(self.devices)

        self.config_entry.async_create_background_task(self.hass, _fetch(), f"{DOMAIN}_failure_{fab}")

    # ---------------------------------------------------------- localisation
    def _localize(self, fab: str, state: DeviceState) -> DeviceState:
        """Swap the English names of the stream for the configured language."""
        if self.catalog:
            # The keys (`program_en`, `phase_en`) stay the cloud's English; a new id keeps its text too.
            return dataclasses.replace(
                state,
                program=catalog_name("program", state.program_id, self.catalog) or state.program,
                phase=catalog_name("phase", state.phase_raw, self.catalog) or state.phase,
                drying_step=state.drying_step
                and (catalog_name("drying_step", state.drying_step_raw, self.catalog) or state.drying_step),
                program_type=state.program_type
                and (catalog_name("program_type", state.program_type_raw, self.catalog) or state.program_type),
            )
        if not self.language:
            return state
        prog = self._names["program"].get(state.program_id or -1)
        phase = self._names["phase"].get(state.phase_raw or -1)
        if (state.program_id and prog is None) or (state.phase_raw and phase is None):
            self._queue_names(fab)
        return dataclasses.replace(
            state, program=prog or state.program, phase=phase or state.phase
        )

    def _learn(self, raw_state: dict[str, Any] | None) -> None:
        prog, phase = learn_names(raw_state)
        if prog:
            self._names["program"][prog[0]] = prog[1]
        if phase:
            self._names["phase"][phase[0]] = phase[1]

    def program_label(self, program_id: int | None, fallback: str | None) -> str | None:
        if name := catalog_name("program", program_id, self.catalog):
            return name
        if self.language and program_id:
            return self._names["program"].get(program_id) or fallback
        return fallback

    def _queue_names(self, fab: str) -> None:
        """Fetch the current state once in the configured language to learn new names."""
        dev = self.devices.get(fab)
        if dev is None:
            return
        attempt = {
            ("program", dev.state.program_id or 0),
            ("phase", dev.state.phase_raw or 0),
        }
        if attempt <= self._name_attempts:
            return  # already asked for exactly these ids; do not hammer the API
        task = self._name_tasks.get(fab)
        if task and not task.done():
            return
        self._name_attempts |= attempt

        async def _fetch() -> None:
            try:
                self._learn(await self.api.get_state(fab))
            except (MieleApiError, MieleAuthError) as err:
                _LOGGER.debug("names for %s: %s", fab, err)
                return
            dev = self.devices.get(fab)
            if dev is not None:
                dev.state = self._localize(fab, dev.state)
            self._save_soon()
            self.async_set_updated_data(self.devices)

        self._name_tasks[fab] = self.config_entry.async_create_background_task(
            self.hass, _fetch(), f"{DOMAIN}_names_{fab}"
        )

    # -------------------------------------------------------------- last used
    def _schedule_last_used(self, fab: str) -> None:
        task = self._last_used_tasks.get(fab)
        if task and not task.done():
            task.cancel()

        async def _later() -> None:
            await asyncio.sleep(LAST_USED_DELAY_SECONDS)
            await self._fetch_last_used(fab)
            self.async_set_updated_data(self.devices)

        self._last_used_tasks[fab] = self.config_entry.async_create_background_task(
            self.hass, _later(), f"{DOMAIN}_last_used_{fab}"
        )

    async def _refresh_last_used(self, *, stale_only: bool) -> None:
        now = dt_util.utcnow()
        for fab, dev in self.devices.items():
            if dev.type_raw not in LAST_USED_TYPES:
                continue
            if (
                stale_only
                and dev.last_used_at
                and now - dev.last_used_at < timedelta(minutes=LAST_USED_REFRESH_MINUTES)
            ):
                continue
            await self._fetch_last_used(fab)

    async def _fetch_last_used(self, fab: str) -> None:
        dev = self.devices.get(fab)
        if dev is None:
            return
        try:
            raw = await self.api.get_last_used(fab)
        except MieleApiError as err:
            if err.status == 403 and not self._consent_warned:
                self._consent_warned = True
                _LOGGER.warning(
                    "Miele refuses cycle history: grant the appliance statistics consent in the Miele app"
                )
            else:
                _LOGGER.debug("lastUsedPrograms for %s: %s", fab, err)
            dev.last_used_at = dt_util.utcnow()
            return
        dev.last_used_at = dt_util.utcnow()
        if isinstance(raw, list):
            self._watch(
                dev,
                "last_used",
                {"lastUsedPrograms.energyMonitoring": [i.get("energyMonitoring") for i in raw if isinstance(i, dict)]},
            )
        if dev.tracker.reconcile(parse_last_used(raw), now=dt_util.utcnow()):
            self._save_soon()
        self._after_tracker(dev)
