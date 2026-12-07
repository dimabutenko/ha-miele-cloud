"""The data source: the Miele app API, the appliance list and one event stream per appliance."""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass, field
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import CONF_MAPPI, CONSUMPTION_DELAY_SECONDS, DOMAIN, SSE_MAX_SECONDS
from .mappi_api import MappiApi, MappiAuthError, MappiError
from .mappi_model import (
    ApplianceList,
    ApplianceState,
    ApplianceTree,
    Listed,
    PatchError,
    parse_appliance,
)

_LOGGER = logging.getLogger(__name__)

CONSUMPTION_INTERVAL_SECONDS = 6 * 3600
# Values outlive a reconnect of a stream for this long.
STALE_AFTER = timedelta(minutes=5)
# A connection that lasted this long was fine.
LASTED_SECONDS = 120
# Whether the stream of the appliance list lives beside the appliance streams is not verified: the
# server closes a stream when the same login opens another one of the same appliance. After this many
# streams closed early within the window the list is only asked now and then.
MAX_EARLY_DROPS = 4
EARLY_DROP_WINDOW = 3600
LIST_POLL_SECONDS = 15 * 60


@dataclass
class MappiAppliance:
    appliance_id: str
    tree: ApplianceTree = field(default_factory=ApplianceTree)
    consumption: Any = None
    connected: bool = False
    last_event_at: datetime | None = None
    last_error: str | None = None
    cycle_ended: asyncio.Event = field(default_factory=asyncio.Event)

    state: ApplianceState | None = None  # parsed from the tree whenever it changes

    def fresh(self, now: datetime) -> bool:
        if self.connected:
            return True
        return self.last_event_at is not None and now - self.last_event_at < STALE_AFTER


class MappiSource:
    def __init__(
        self,
        hass: HomeAssistant,
        entry,
        language: str,
        on_change: Callable[[str], None],
        on_heartbeat: Callable[[str], None],
        on_list: Callable[[], None],
    ) -> None:
        self.on_change = on_change
        self.on_heartbeat = on_heartbeat
        self.on_list = on_list
        self.hass = hass
        self.entry = entry
        self.listing = ApplianceList()
        self.appliances: dict[str, MappiAppliance] = {}  # by serial number
        self.auth_failed = False
        self.list_polled = False  # the list stream was given up
        self._early_drops: list[float] = []  # loop times
        self.api = MappiApi(
            async_get_clientsession(hass), entry.data[CONF_MAPPI], language, self._save_login
        )
        self._tasks: list[asyncio.Task] = []

    def _save_login(self, login: dict[str, Any]) -> None:
        # The user may have logged in again in the meantime.
        if (self.entry.data.get(CONF_MAPPI) or {}).get("login_id") != login.get("login_id"):
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_MAPPI: login}
        )

    async def write_setting(self, serial: str, setting_id: int, value: Any) -> None:
        """The new value comes back through the stream."""
        appliance = self.appliances.get(serial)
        if appliance is None:
            raise MappiError("the appliance is not known to the app API")
        await self.api.write_setting(appliance.appliance_id, setting_id, value)

    async def write_control(
        self, serial: str, path: str, value: Any, control_id: int | None = None
    ) -> None:
        """Without `control_id` the control that runs the programs."""
        appliance = self.appliances.get(serial)
        if control_id is None and appliance and appliance.state:
            control_id = appliance.state.program.control_id
        if appliance is None or control_id is None:
            raise MappiError("the appliance offers no program control right now")
        await self.api.write_control(appliance.appliance_id, control_id, path, value)

    def cycle_ended(self, serial: str) -> None:
        if appliance := self.appliances.get(serial):
            appliance.cycle_ended.set()

    def _login_failed(self, err: MappiAuthError) -> None:
        if self.auth_failed:
            return
        self.auth_failed = True
        _LOGGER.error("Miele rejected the login (%s), starting reauthentication", err)
        self.entry.async_start_reauth(self.hass)
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        for serial, appliance in self.appliances.items():
            appliance.connected = False
            self.on_change(serial)

    def _spawn(self, coro, name: str) -> asyncio.Task:
        task = self.entry.async_create_background_task(self.hass, coro, name)
        self._tasks.append(task)
        return task

    async def async_load_list(self) -> dict[str, Listed]:
        """The appliances of the account, asked once (at setup)."""
        self.listing.handle("FULL", await self.api.list_appliances())
        return self.listing.appliances()

    def start(self) -> None:
        """Follow the appliances and the list (background tasks)."""
        self._follow_new()
        self._spawn(self._follow_list(), f"{DOMAIN}_list")

    def _follow_new(self) -> None:
        for serial, listed in self.listing.appliances().items():
            if serial in self.appliances:
                continue
            appliance = self.appliances[serial] = MappiAppliance(listed.appliance_id)
            number = len(self.appliances)
            self._spawn(self._follow(serial, appliance), f"{DOMAIN}_appliance_{number}")
            self._spawn(self._consumption(serial, appliance), f"{DOMAIN}_consumption_{number}")

    def _early_drop(self) -> None:
        now = asyncio.get_running_loop().time()
        self._early_drops = [t for t in self._early_drops if now - t < EARLY_DROP_WINDOW] + [now]

    def _list_changed(self) -> None:
        self._follow_new()
        self.on_list()

    async def _follow_list(self) -> None:
        loop = asyncio.get_running_loop()
        backoff = 5
        while len(self._early_drops) < MAX_EARLY_DROPS:
            started = loop.time()
            received = False
            try:
                stream = self.api.stream("/Appliances", SSE_MAX_SECONDS)
                async with aclosing(stream):
                    async for event, data in stream:
                        received = True
                        if self.listing.handle(event, data):
                            self._list_changed()
                        if len(self._early_drops) >= MAX_EARLY_DROPS:
                            break
            except MappiAuthError as err:
                self._login_failed(err)
                return
            except (MappiError, PatchError) as err:
                _LOGGER.debug("appliance list stream: %s: %s", type(err).__name__, err)
            except Exception as err:  # noqa: BLE001 - undocumented API, keep the stream alive
                _LOGGER.warning("Appliance list stream failed: %s", type(err).__name__)
            if loop.time() - started > LASTED_SECONDS:
                backoff = 5
            else:
                backoff = min(backoff * 2, 600)
                if received:
                    self._early_drop()
            await asyncio.sleep(backoff)
        self.list_polled = True
        _LOGGER.warning(
            "Streams of the Miele app API are closed early again and again; the appliance list is "
            "now asked every %s minutes only",
            LIST_POLL_SECONDS // 60,
        )
        while True:
            try:
                await self.async_load_list()
                self._list_changed()
            except MappiAuthError as err:
                self._login_failed(err)
                return
            except (MappiError, PatchError) as err:
                _LOGGER.debug("appliance list: %s", err)
            await asyncio.sleep(LIST_POLL_SECONDS)

    async def _follow(self, serial: str, appliance: MappiAppliance) -> None:
        loop = asyncio.get_running_loop()
        backoff = 5
        while True:
            started = loop.time()
            received = False
            try:
                stream = self.api.appliance_stream(appliance.appliance_id, SSE_MAX_SECONDS)
                async with aclosing(stream):
                    async for event, data in stream:
                        changed = appliance.tree.handle(event, data)
                        received = True
                        appliance.connected = appliance.tree.data is not None
                        appliance.last_event_at = dt_util.utcnow()
                        if changed:
                            appliance.state = parse_appliance(appliance.tree.data)
                            self.on_change(serial)
                        elif appliance.connected:
                            self.on_heartbeat(serial)
            except MappiAuthError as err:
                self._login_failed(err)
                return
            except (MappiError, PatchError) as err:
                appliance.last_error = f"{type(err).__name__}: {err}"
                _LOGGER.debug("app API stream: %s", appliance.last_error)
            except Exception as err:  # noqa: BLE001 - undocumented API, keep the stream alive
                appliance.last_error = type(err).__name__
                _LOGGER.warning("App API stream failed: %s", appliance.last_error)
            appliance.connected = False
            # A connection that lasted was fine; one that fails at once must not be hammered.
            if loop.time() - started > LASTED_SECONDS:
                backoff = 5
            else:
                backoff = min(backoff * 2, 600)
                if received and not self.list_polled:
                    self._early_drop()
            await asyncio.sleep(backoff)

    async def _consumption(self, serial: str, appliance: MappiAppliance) -> None:
        while True:
            appliance.cycle_ended.clear()
            try:
                appliance.consumption = await self.api.get_consumption(appliance.appliance_id)
                self.on_change(serial)
            except MappiError as err:
                # Optional data: whether the login still works is decided by the streams.
                _LOGGER.debug("consumption statistics: %s", err)
            try:
                async with asyncio.timeout(CONSUMPTION_INTERVAL_SECONDS):
                    await appliance.cycle_ended.wait()
                await asyncio.sleep(CONSUMPTION_DELAY_SECONDS)
            except TimeoutError:
                pass
