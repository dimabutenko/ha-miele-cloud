"""An event entity per appliance: one event for every finished cycle."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import LAST_USED_TYPES
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity, async_add_for_devices

PARALLEL_UPDATES = 0

# `cycle_finished`: the cycle was recorded (the program ended / the appliance was released).
# `cycle_data_ready`: the cloud delivered the exact start/end and the consumption (washers),
# about a minute later. The attributes of both hold the details of the cycle.
EVENT_TYPES = ["cycle_finished", "cycle_data_ready"]


class MieleCycleEvent(MieleEntity, EventEntity):
    _attr_translation_key = "cycle"
    _attr_event_types = EVENT_TYPES

    def __init__(self, coordinator: MieleCoordinator, fab: str) -> None:
        super().__init__(coordinator, fab, "cycle")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.register_event_callback(self._fab, self._on_cycle))

    @callback
    def _on_cycle(self, event_type: str, payload: dict[str, Any]) -> None:
        self._trigger_event(event_type, payload)
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    def factory(coordinator: MieleCoordinator, dev: MieleDevice) -> list[MieleCycleEvent]:
        return [MieleCycleEvent(coordinator, dev.fab)] if dev.type_raw in LAST_USED_TYPES else []

    async_add_for_devices(hass, entry, async_add_entities, factory)
