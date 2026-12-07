"""Buttons for the actions the appliance offers right now (start/stop/pause, power)."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity, async_add_for_devices, write_error
from .mappi_api import MappiError
from .mappi_model import REQUEST_ABORT, REQUEST_PAUSE, REQUEST_START, REQUEST_STOP, request_path

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class MieleButtonDescription(ButtonEntityDescription):
    requests: tuple[int, ...]  # user requests, the preferred one first
    control: int | None = None  # None = the control that runs the programs
    off: bool | None = None  # offered only while the appliance is off (True) or on (False)


# The power requests and their controls are the app's own; they have not been sent from here yet.
BUTTONS: tuple[MieleButtonDescription, ...] = (
    MieleButtonDescription(key="start", translation_key="start", requests=(REQUEST_START,)),
    MieleButtonDescription(key="stop", translation_key="stop", requests=(REQUEST_ABORT, REQUEST_STOP)),
    MieleButtonDescription(key="pause", translation_key="pause", requests=(REQUEST_PAUSE,)),
    MieleButtonDescription(key="power_on", translation_key="power_on", requests=(1,), control=5, off=True),
    MieleButtonDescription(key="power_off", translation_key="power_off", requests=(2,), control=1, off=False),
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
        """The user request that does what this button does, if offered now."""
        app, wanted = self.device.app, self.entity_description
        if app is None:
            return None
        if wanted.control is None:
            offered = app.program.requests if app.program.control_id is not None else ()
        else:
            offered = app.requests.get(wanted.control, ())
        if wanted.off is not None and (self.device.state.status_raw == 1) is not wanted.off:
            return None
        return next((r for r in wanted.requests if r in offered), None)

    @property
    def available(self) -> bool:
        return super().available and self._request is not None

    async def async_press(self) -> None:
        if (request := self._request) is None:
            return
        try:
            await self.coordinator.mappi.write_control(
                self._fab, request_path(request), True, self.entity_description.control
            )
        except MappiError as err:
            raise write_error("command_rejected", err) from err


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    def factory(coordinator: MieleCoordinator, dev: MieleDevice) -> list[MieleButton]:
        return [MieleButton(coordinator, dev.fab, d) for d in BUTTONS]

    async_add_for_devices(hass, entry, async_add_entities, factory)
