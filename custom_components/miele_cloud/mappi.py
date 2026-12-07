"""The second, optional data source: the Miele app API, one event stream per appliance.

Nothing here may disturb the public API: a failure, an expired login included, only stops this source.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass, field
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .const import CONF_MAPPI, DOMAIN, LAST_USED_DELAY_SECONDS, SSE_MAX_SECONDS
from .mappi_api import MappiApi, MappiAuthError, MappiError
from .mappi_model import (
    ApplianceState,
    ApplianceTree,
    PatchError,
    match_appliances,
    parse_appliance,
)

_LOGGER = logging.getLogger(__name__)

CONSUMPTION_INTERVAL_SECONDS = 6 * 3600
ISSUE_LOGIN = "mappi_login"
# Values outlive a reconnect of the stream for this long.
STALE_AFTER = timedelta(minutes=5)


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
        self, hass: HomeAssistant, entry, language: str, on_change: Callable[[str], None]
    ) -> None:
        self.on_change = on_change
        self.hass = hass
        self.entry = entry
        self.appliances: dict[str, MappiAppliance] = {}  # by serial number
        self.auth_failed = False
        self.api = MappiApi(
            async_get_clientsession(hass), entry.data[CONF_MAPPI], language, self._save_login
        )
        self._tasks: list[asyncio.Task] = []

    def _save_login(self, login: dict[str, Any]) -> None:
        # The user may have logged out or in again in the meantime.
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

    async def write_control(self, serial: str, path: str, value: Any) -> None:
        appliance = self.appliances.get(serial)
        control = appliance.state.program.control_id if appliance and appliance.state else None
        if control is None:
            raise MappiError("the appliance offers no program control right now")
        await self.api.write_control(appliance.appliance_id, control, path, value)

    def cycle_ended(self, serial: str) -> None:
        if appliance := self.appliances.get(serial):
            appliance.cycle_ended.set()

    def _login_failed(self, err: MappiAuthError) -> None:
        if self.auth_failed:
            return
        self.auth_failed = True
        _LOGGER.error(
            "The login of the Miele app API was rejected (%s). Log in again in the options of the "
            "integration; everything from the public API keeps working",
            err,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_LOGIN,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_LOGIN,
        )
        current = asyncio.current_task()
        for task in self._tasks:
            if task is not current:
                task.cancel()
        for serial, appliance in self.appliances.items():
            appliance.connected = False
            self.on_change(serial)

    def _spawn(self, coro, name: str) -> None:
        self._tasks.append(self.entry.async_create_background_task(self.hass, coro, name))

    async def run(self, serials: set[str]) -> None:
        """Find the appliances, then follow them (run as a background task)."""
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_LOGIN)
        backoff = 30
        while True:
            try:
                found = match_appliances(await self.api.list_appliances(), serials)
                break
            except MappiAuthError as err:
                self._login_failed(err)
                return
            except MappiError as err:
                _LOGGER.debug("appliance list: %s (retry in %ss)", err, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 900)
        if not found:
            _LOGGER.warning("The Miele app API lists none of the appliances of this account")
            return
        for number, (serial, appliance_id) in enumerate(found.items(), 1):
            appliance = self.appliances[serial] = MappiAppliance(appliance_id)
            self._spawn(self._follow(serial, appliance), f"{DOMAIN}_mappi_{number}")
            self._spawn(self._consumption(serial, appliance), f"{DOMAIN}_mappi_consumption_{number}")

    async def _follow(self, serial: str, appliance: MappiAppliance) -> None:
        loop = asyncio.get_running_loop()
        backoff = 5
        while True:
            started = loop.time()
            try:
                stream = self.api.appliance_stream(appliance.appliance_id, SSE_MAX_SECONDS)
                async with aclosing(stream):
                    async for event, data in stream:
                        changed = appliance.tree.handle(event, data)
                        appliance.connected = appliance.tree.data is not None
                        appliance.last_event_at = dt_util.utcnow()
                        if changed:
                            appliance.state = parse_appliance(appliance.tree.data)
                            self.on_change(serial)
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
            backoff = 5 if loop.time() - started > 120 else min(backoff * 2, 600)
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
                await asyncio.sleep(LAST_USED_DELAY_SECONDS)
            except TimeoutError:
                pass
