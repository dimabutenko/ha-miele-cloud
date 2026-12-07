"""Base entity and the helper that adds entities for new devices."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice


class MieleEntity(CoordinatorEntity[MieleCoordinator]):
    _attr_has_entity_name = True
    _live = True  # unavailable without a recent state of the appliance

    def __init__(self, coordinator: MieleCoordinator, fab: str, key: str) -> None:
        super().__init__(coordinator)
        self._fab = fab
        self._attr_unique_id = f"{fab}_{key}"
        dev = coordinator.devices[fab]
        # Only what is known is passed: the registry keeps the rest.
        hardware = {"hw_version": dev.listed.material} if dev.listed.material else {}
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, fab)},
            manufacturer="Miele",
            name=f"Miele {dev.name}",
            model=dev.tech_type,
            serial_number=fab,
            **hardware,
        )

    @property
    def device(self) -> MieleDevice:
        return self.coordinator.devices[self._fab]

    @property
    def available(self) -> bool:
        dev = self.coordinator.devices.get(self._fab)
        return super().available and dev is not None and (not self._live or dev.app is not None)


def write_error(key: str, error: Exception | None = None) -> HomeAssistantError:
    """An error of a command, in the language of the user (`exceptions` of the translations)."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"error": str(error)} if error else None,
    )


@callback
def async_add_for_devices(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[MieleCoordinator, MieleDevice], list[Entity]],
) -> None:
    """Add entities for every known device now and for devices that show up later."""
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _add() -> None:
        new = [fab for fab in coordinator.devices if fab not in known]
        entities: list[Entity] = []
        for fab in new:
            known.add(fab)
            entities.extend(factory(coordinator, coordinator.devices[fab]))
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(_add))
    _add()
