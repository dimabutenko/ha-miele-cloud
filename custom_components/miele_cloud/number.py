"""Initial values: what the appliance had already counted when the integration was set up."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import LAST_USED_TYPES, WATER_TYPES
from .app_entities import async_add_app_numbers
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity, async_add_for_devices

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class MieleNumberDescription(NumberEntityDescription):
    offset_key: str
    types: set[int]


# The API has no lifetime figures, but the appliance shows them in its menu: type in what it
# shows now (once) and the `*_total` sensors continue from there. Energy and water only where the cloud
# reports consumption, otherwise the total would stay stuck at the typed-in value.
NUMBERS: tuple[MieleNumberDescription, ...] = (
    MieleNumberDescription(
        key="initial_runtime",
        translation_key="initial_runtime",
        offset_key="runtime_h",
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        native_min_value=0,
        native_max_value=100000,
        native_step=0.1,
        types=LAST_USED_TYPES,
    ),
    MieleNumberDescription(
        key="initial_energy",
        translation_key="initial_energy",
        offset_key="energy_kwh",
        device_class=NumberDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        native_min_value=0,
        native_max_value=1000000,
        native_step=0.01,
        types=WATER_TYPES,
    ),
    MieleNumberDescription(
        key="initial_water",
        translation_key="initial_water",
        offset_key="water_l",
        device_class=NumberDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        native_min_value=0,
        native_max_value=10000000,
        native_step=0.1,
        types=WATER_TYPES,
    ),
)


class MieleNumber(MieleEntity, NumberEntity):
    entity_description: MieleNumberDescription
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: MieleCoordinator, fab: str, description: MieleNumberDescription) -> None:
        super().__init__(coordinator, fab, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        return self.device.readings.get(self.entity_description.offset_key)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.set_offset(self._fab, self.entity_description.offset_key, value)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    def factory(coordinator: MieleCoordinator, dev: MieleDevice) -> list[MieleNumber]:
        return [MieleNumber(coordinator, dev.fab, d) for d in NUMBERS if dev.type_raw in d.types]

    async_add_for_devices(hass, entry, async_add_entities, factory)
    async_add_app_numbers(entry, async_add_entities)
