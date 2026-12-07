"""Binary sensors: door, failure, notification and remote-control flags."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .app_entities import async_add_app_binary_sensors
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .model import is_anti_crease
from .entity import MieleEntity, async_add_for_devices

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class MieleBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[MieleDevice], bool | None]


BINARY_SENSORS: tuple[MieleBinaryDescription, ...] = (
    MieleBinaryDescription(
        key="running",
        translation_key="running",
        device_class=BinarySensorDeviceClass.RUNNING,
        value_fn=lambda d: d.tracker.is_running(d.state),
    ),
    # On from the moment the remaining time reaches zero (or the status says "end of cycle")
    # until the appliance is released; the right trigger for "laundry is done" automations.
    MieleBinaryDescription(
        key="finished",
        translation_key="finished",
        value_fn=lambda d: d.tracker.is_finished(d.state),
    ),
    # The drum still turns now and then until the user confirms on the appliance (not a part of
    # the program: the cycle is finished when this starts).
    MieleBinaryDescription(
        key="anti_crease",
        translation_key="anti_crease",
        value_fn=lambda d: is_anti_crease(d.state),
    ),
    MieleBinaryDescription(
        key="door",
        translation_key="door",
        device_class=BinarySensorDeviceClass.DOOR,
        value_fn=lambda d: d.state.door_open,
    ),
    MieleBinaryDescription(
        key="failure",
        translation_key="failure",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: d.state.failure,
    ),
    MieleBinaryDescription(
        key="notification",
        translation_key="notification",
        value_fn=lambda d: d.state.info,
    ),
    MieleBinaryDescription(
        key="smart_grid",
        translation_key="smart_grid",
        value_fn=lambda d: d.state.smart_grid,
    ),
    MieleBinaryDescription(
        key="remote_control",
        translation_key="remote_control",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.state.full_remote_control,
    ),
    MieleBinaryDescription(
        key="mobile_start",
        translation_key="mobile_start",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.state.mobile_start,
    ),
)


class MieleBinarySensor(MieleEntity, BinarySensorEntity):
    entity_description: MieleBinaryDescription

    def __init__(
        self, coordinator: MieleCoordinator, fab: str, description: MieleBinaryDescription
    ) -> None:
        super().__init__(coordinator, fab, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.device)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    def factory(coordinator: MieleCoordinator, dev: MieleDevice) -> list[MieleBinarySensor]:
        return [MieleBinarySensor(coordinator, dev.fab, d) for d in BINARY_SENSORS]

    async_add_for_devices(hass, entry, async_add_entities, factory)
    async_add_app_binary_sensors(entry, async_add_entities)
