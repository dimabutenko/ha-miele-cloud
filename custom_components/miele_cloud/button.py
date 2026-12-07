"""Buttons for the actions offered right now (start/stop/pause, power).

Start, stop and pause go through the app API when it offers them, else through the public API.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import MieleApiError
from .const import ACTION_PAUSE, ACTION_START, ACTION_STOP
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity, async_add_for_devices, write_error
from .mappi_api import MappiError
from .mappi_model import REQUEST_ABORT, REQUEST_PAUSE, REQUEST_START, REQUEST_STOP, request_path

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class MieleButtonDescription(ButtonEntityDescription):
    payload: dict[str, Any]
    allowed: Callable[[dict[str, Any]], bool]
    requests: tuple[int, ...] = ()  # user requests of the app API, the preferred one first


def _process(value: int) -> Callable[[dict[str, Any]], bool]:
    return lambda actions: value in (actions.get("processAction") or [])


BUTTONS: tuple[MieleButtonDescription, ...] = (
    MieleButtonDescription(
        key="start",
        translation_key="start",
        requests=(REQUEST_START,),
        payload={"processAction": ACTION_START},
        allowed=_process(ACTION_START),
    ),
    MieleButtonDescription(
        key="stop",
        translation_key="stop",
        requests=(REQUEST_ABORT, REQUEST_STOP),
        payload={"processAction": ACTION_STOP},
        allowed=_process(ACTION_STOP),
    ),
    MieleButtonDescription(
        key="pause",
        translation_key="pause",
        requests=(REQUEST_PAUSE,),
        payload={"processAction": ACTION_PAUSE},
        allowed=_process(ACTION_PAUSE),
    ),
    MieleButtonDescription(
        key="power_on",
        translation_key="power_on",
        payload={"powerOn": True},
        allowed=lambda a: a.get("powerOn") is True,
    ),
    MieleButtonDescription(
        key="power_off",
        translation_key="power_off",
        payload={"powerOff": True},
        allowed=lambda a: a.get("powerOff") is True,
    ),
)


class MieleButton(MieleEntity, ButtonEntity):
    entity_description: MieleButtonDescription

    def __init__(
        self, coordinator: MieleCoordinator, fab: str, description: MieleButtonDescription
    ) -> None:
        super().__init__(coordinator, fab, description.key)
        self.entity_description = description

    @property
    def _request(self) -> int | None:
        """The user request of the app API that does what this button does, if offered now."""
        app = self.device.app
        if app is None or app.program.control_id is None or self.coordinator.mappi is None:
            return None
        return next((r for r in self.entity_description.requests if r in app.program.requests), None)

    @property
    def available(self) -> bool:
        return super().available and (
            self._request is not None or self.entity_description.allowed(self.device.actions)
        )

    async def async_press(self) -> None:
        if (request := self._request) is not None:
            try:
                await self.coordinator.mappi.write_control(self._fab, request_path(request), True)
            except MappiError as err:
                raise write_error("command_rejected", err) from err
        else:
            try:
                await self.coordinator.api.put_action(self._fab, self.entity_description.payload)
            except MieleApiError as err:
                raise write_error("command_rejected", err) from err
        await self.coordinator.async_request_refresh()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    def factory(coordinator: MieleCoordinator, dev: MieleDevice) -> list[MieleButton]:
        return [MieleButton(coordinator, dev.fab, d) for d in BUTTONS]

    async_add_for_devices(hass, entry, async_add_entities, factory)
