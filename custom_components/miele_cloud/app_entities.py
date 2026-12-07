"""Entities of the second source (the Miele app API).

They appear once the app API has delivered what they show, and depend on nothing but that source.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfMass,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, DRYING_TYPES, SPIN_TYPES
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity
from .mappi_api import MappiError
from .mappi_model import (
    EXTRAS,
    NUMBER_SETTINGS,
    SELECT_SETTINGS,
    SWITCH_SETTINGS,
    Value,
    catalog_name,
    consumption_total,
    message_text,
    number,
    setting_options,
    writable,
)

# Settings that have an entity of their own (or feed an existing one).
_NAMED_SETTINGS = {454, 455, 456, 457, 458, 480, 481}
# Read-only sensors that show a setting under their own name; all others are `app_setting_<id>`.
_SETTING_SENSORS = {
    454: "app_twindos_1_dose", 456: "app_twindos_2_dose", 458: "app_cooling_temperature",
    480: "twindos_1_level", 481: "twindos_2_level",  # of sensor.py, which does not create them again
}
_SETTING_UNITS = {
    "PERCENT": PERCENTAGE,
    "MILLILITER": UnitOfVolume.MILLILITERS,
    "CELSIUS_AS_CELSIUS": UnitOfTemperature.CELSIUS,
    "MINUTES_AS_HH_MM": UnitOfTime.MINUTES,
    "SECONDS_AS_HH_MM": UnitOfTime.SECONDS,
    "RPM": "rpm",
    "HERTZ": UnitOfFrequency.HERTZ,
    "WATER_HARDNESS_DH": "\u00b0dH",
}


@dataclass(frozen=True, kw_only=True)
class AppDescription:
    key: str
    value: Callable[[MieleDevice], Any]
    exists: Callable[[MieleDevice], bool]
    attrs: Callable[[MieleDevice], dict[str, Any]] | None = None
    translation_key: str | None = None  # defaults to the key
    placeholders: dict[str, str] | None = None
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    precision: int | None = None
    category: EntityCategory | None = None
    enabled: bool = True
    setting: int | None = None  # the setting a switch, number or select writes


def _text(item: Value | None, language: str | None = None) -> Any:
    """The state of a value of any kind."""
    if item is None or item.value is None:
        return None
    if isinstance(item.value, str):
        # A language without a catalogue takes Miele's text, and English where there is none.
        if name := catalog_name("value", item.value, language if language or item.label else "en"):
            return name
    if item.label:
        return item.label[:255]
    if isinstance(item.value, bool):
        return "on" if item.value else "off"
    if isinstance(item.value, (int, float)):
        return item.value
    if isinstance(item.value, list):
        return ", ".join(str(v) for v in item.value)[:255]
    return str(item.value)[:255]


def _setting(ident: int) -> Callable[[MieleDevice], Any]:
    return lambda d: _text(d.app.settings.get(ident), d.catalog)


def _parameter(d: MieleDevice, ident: int) -> Value | None:
    return d.app.program.parameters.get(ident)


def _flag(d: MieleDevice, ident: int) -> bool | None:
    item = _parameter(d, ident)
    return item.value if item and isinstance(item.value, bool) else None


def _code(item: Value | None) -> dict[str, Any]:
    return {"code": item.value if item else None}


def _extras(d: MieleDevice) -> dict[str, Value]:
    return {key: item for ident, key in EXTRAS.items() if (item := _parameter(d, ident))}


def _extra_name(d: MieleDevice, key: str, item: Value) -> str:
    washer = catalog_name("extra_washer", item.id, d.catalog) if d.type_raw in SPIN_TYPES else None
    return washer or catalog_name("extra", item.id, d.catalog) or item.name or key


def _extras_state(d: MieleDevice) -> str | None:
    found = _extras(d)
    if not found:
        return None
    active = [_extra_name(d, key, item) for key, item in found.items() if item.value is True]
    return ", ".join(active)[:255] if active else "none"


def _statistic(key: str, ident: int, divisor: int = 1, **kwargs: Any) -> AppDescription:
    return AppDescription(
        key=key,
        value=lambda d: number(d.app.statistics, ident, divisor),
        exists=lambda d: ident in d.app.statistics,
        **kwargs,
    )


# Detail 660 of the dryer: the level the laundry has reached so far (matched against the selected level
# of two recorded cycles; 4 and anything above 7 were never seen and are shown as numbers).
_DRYNESS = {0: "none", 2: "hand_iron_2", 3: "hand_iron_1", 5: "normal", 6: "normal_plus", 7: "extra_dry"}


def _dryness(d: MieleDevice) -> Any:
    code = number(d.app.program.details, 660)
    return None if code is None else _DRYNESS.get(code, code)


def _load(key: str, ident: int, types: set[int]) -> AppDescription:
    """A load in grams of the selected program; 0 means not known (yet)."""
    return AppDescription(
        key=key,
        value=lambda d: (number(d.app.program.details, ident) or 0) / 1000 or None,
        exists=lambda d: d.type_raw in types,
        unit=UnitOfMass.KILOGRAMS,
        device_class=SensorDeviceClass.WEIGHT,
        precision=1,
    )


def _container(n: int) -> list[AppDescription]:
    """TwinDos container 1 or 2."""
    detergent, dose, state, used = 453 + 2 * n, 452 + 2 * n, 19906 + n, 19904 + n
    return [
        AppDescription(
            key=f"app_twindos_{n}_detergent",
            value=_setting(detergent),
            attrs=lambda d: _code(d.app.settings.get(detergent)),
            exists=lambda d: detergent in d.app.settings,
        ),
        AppDescription(
            key=f"app_twindos_{n}_dose",
            value=lambda d: number(d.app.settings, dose),
            exists=lambda d: dose in d.app.settings,
            unit=UnitOfVolume.MILLILITERS,
            category=EntityCategory.DIAGNOSTIC,
        ),
        # the meaning of the codes is not known yet
        _statistic(f"app_twindos_{n}_state", state, category=EntityCategory.DIAGNOSTIC),
        _statistic(f"app_twindos_{n}_used_last", used, unit=UnitOfVolume.MILLILITERS),
        AppDescription(
            key=f"app_twindos_{n}_used_total",
            value=lambda d: consumption_total(d.app_consumption, used),
            exists=lambda d: consumption_total(d.app_consumption, used) is not None,
            unit=UnitOfVolume.MILLILITERS,
            device_class=SensorDeviceClass.VOLUME,
            state_class=SensorStateClass.TOTAL_INCREASING,
        ),
    ]


SENSORS: tuple[AppDescription, ...] = (
    *_container(1),
    *_container(2),
    _load("app_load_detected", 638, SPIN_TYPES),  # weighed by the washer; the dryer reports none
    _load("app_load_max", 478, SPIN_TYPES | DRYING_TYPES),
    AppDescription(
        key="app_dryness_reached",
        value=_dryness,
        attrs=lambda d: {"code": number(d.app.program.details, 660)},
        exists=lambda d: d.type_raw in DRYING_TYPES,
    ),
    AppDescription(
        key="app_cooling_temperature",  # what the dryer cools down to; it reports no current temperature
        value=lambda d: number(d.app.settings, 458),
        exists=lambda d: 458 in d.app.settings,
        unit=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
    ),
    AppDescription(
        key="app_soiling",
        value=lambda d: _text(_parameter(d, 292), d.catalog),
        attrs=lambda d: _code(_parameter(d, 292)),
        exists=lambda d: d.type_raw in SPIN_TYPES,
    ),
    AppDescription(
        key="app_twindos_choice",
        value=lambda d: _text(_parameter(d, 668), d.catalog),
        attrs=lambda d: {
            **_code(_parameter(d, 668)),
            "compartment_1": _flag(d, 669),
            "compartment_2": _flag(d, 670),
            "automatic_dosing": _flag(d, 341),
        },
        exists=lambda d: d.type_raw in SPIN_TYPES,
    ),
    AppDescription(
        key="app_notifications",
        value=lambda d: None,  # AppMessages: the texts depend on the language of Home Assistant
        exists=lambda d: True,
    ),
    AppDescription(
        key="app_extras",
        value=_extras_state,
        attrs=lambda d: {"active": [k for k, i in _extras(d).items() if i.value is True]},
        exists=lambda d: d.type_raw in SPIN_TYPES | DRYING_TYPES,
    ),
    _statistic(
        "app_operating_hours", 19, unit=UnitOfTime.HOURS, device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    _statistic(
        "app_energy_total", 1, 1000, unit=UnitOfEnergy.KILO_WATT_HOUR, precision=2,
        device_class=SensorDeviceClass.ENERGY, state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    _statistic(
        "app_water_total", 2, 1000, unit=UnitOfVolume.LITERS, precision=1,
        device_class=SensorDeviceClass.WATER, state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    _statistic("app_hygiene_counter", 19903, category=EntityCategory.DIAGNOSTIC),
    _statistic("app_hygiene_threshold", 19904, category=EntityCategory.DIAGNOSTIC),
    AppDescription(
        key="app_faults",
        value=lambda d: None if d.app.faults is None else sum(f.get("numberOfOccurences") or 0 for f in d.app.faults),
        attrs=lambda d: {
            "faults": [
                {
                    "code": f.get("code"),
                    "active": f.get("isCurrentlyActive"),
                    "count": f.get("numberOfOccurences"),
                    "last": f.get("lastOccuredAt"),
                }
                for f in d.app.faults or []
                if f.get("numberOfOccurences") or f.get("isCurrentlyActive")
            ]
        },
        exists=lambda d: d.app.faults is not None,
        category=EntityCategory.DIAGNOSTIC,
        enabled=False,
    ),
)


def _sensor_key(ident: int) -> str:
    return _SETTING_SENSORS.get(ident, f"app_setting_{ident}")


# The kinds of control: their settings and what the value has to look like.
_SWITCHES = (SWITCH_SETTINGS, lambda i: isinstance(i.value, bool))
_NUMBERS = (NUMBER_SETTINGS, lambda i: i.minimum is not None and i.maximum is not None)
_SELECTS = (SELECT_SETTINGS, lambda i: bool(i.choices))


def _controls_of(d: MieleDevice, ids: tuple[int, ...], fits: Callable[[Value], bool]) -> list[int]:
    """The settings of `ids` that the appliance lets be changed."""
    return [i for i in ids if writable(d.app.settings.get(i)) and fits(d.app.settings[i])]


def _sensor_descriptions(d: MieleDevice) -> list[AppDescription]:
    """The fixed sensors that apply, and one for every other setting of the appliance.

    A setting with a switch, number or list gets none: it would show the same value twice.
    """
    controlled = {i for kind in (_SWITCHES, _NUMBERS, _SELECTS) for i in _controls_of(d, *kind)}
    replaced = {_sensor_key(i) for i in controlled}
    result = [desc for desc in SENSORS if desc.key not in replaced and desc.exists(d)]
    for ident, item in d.app.settings.items():
        if ident in _NAMED_SETTINGS or ident in controlled:
            continue
        result.append(
            AppDescription(
                key=_sensor_key(ident),
                translation_key="app_setting",
                placeholders={"name": f"{item.name.strip()} ({ident})" if item.name else str(ident)},
                value=_setting(ident),
                exists=lambda d: True,
                unit=None if item.label else _SETTING_UNITS.get(item.data_format),
                category=EntityCategory.DIAGNOSTIC,
                enabled=False,
            )
        )
    return result


def _binary_descriptions(d: MieleDevice) -> list[AppDescription]:
    result = []
    if d.type_raw in SPIN_TYPES:
        result.append(
            AppDescription(
                key="app_cap",
                value=lambda d: _flag(d, 46),
                attrs=lambda d: {"type": _text(_parameter(d, 47), d.catalog), **_code(_parameter(d, 47))},
                exists=lambda d: True,
            )
        )
    for ident, key in EXTRAS.items():
        if ident in d.app.program.parameters:
            result.append(
                AppDescription(
                    key=f"app_extra_{key}",
                    value=lambda d, ident=ident: _flag(d, ident),
                    exists=lambda d: True,
                    enabled=False,
                )
            )
    return result


def _writable_descriptions(ids: tuple[int, ...], fits: Callable[[Value], bool]):
    """One entity for every setting of `_controls_of`."""

    def _descriptions(d: MieleDevice) -> list[AppDescription]:
        return [
            AppDescription(
                key=f"app_set_{ident}",
                value=lambda d, ident=ident: d.app.settings[ident].value,
                exists=lambda d: True,
                unit=_SETTING_UNITS.get(d.app.settings[ident].data_format),
                category=EntityCategory.CONFIG,
                setting=ident,
            )
            for ident in _controls_of(d, ids, fits)
        ]

    return _descriptions


class _AppEntity(MieleEntity):
    def __init__(self, coordinator: MieleCoordinator, fab: str, description: AppDescription) -> None:
        super().__init__(coordinator, fab, description.key)
        self._description = description
        self._attr_translation_key = description.translation_key or description.key
        if description.placeholders:
            self._attr_translation_placeholders = description.placeholders
        self._attr_entity_category = description.category
        self._attr_entity_registry_enabled_default = description.enabled

    @property
    def available(self) -> bool:
        # Not tied to the public API: only the app API decides.
        dev = self.coordinator.devices.get(self._fab)
        return dev is not None and dev.app is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self._description.attrs
        return fn(self.device) if fn and self.available else None


class AppSensor(_AppEntity, SensorEntity):
    def __init__(self, coordinator: MieleCoordinator, fab: str, description: AppDescription) -> None:
        super().__init__(coordinator, fab, description)
        self._attr_native_unit_of_measurement = description.unit
        self._attr_device_class = description.device_class
        self._attr_state_class = description.state_class
        self._attr_suggested_display_precision = description.precision

    @property
    def native_value(self) -> Any:
        return self._description.value(self.device) if self.available else None


class AppMessages(AppSensor):
    """Everything the appliance asks for or tells right now, as a list of texts."""

    def _messages(self) -> list[str]:
        language = self.coordinator.hass.config.language
        return [message_text(n, language) for n in self.device.app.notifications]

    @property
    def native_value(self) -> str | None:
        if not self.available:
            return None
        return "; ".join(self._messages())[:255] or "none"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.available:
            return None
        return {"messages": self._messages(), "notifications": self.device.app.notifications}


def _sensor(coordinator: MieleCoordinator, fab: str, description: AppDescription) -> AppSensor:
    cls = AppMessages if description.key == "app_notifications" else AppSensor
    return cls(coordinator, fab, description)


class AppBinarySensor(_AppEntity, BinarySensorEntity):
    @property
    def is_on(self) -> bool | None:
        return self._description.value(self.device) if self.available else None


@callback
def _async_add(
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    descriptions: Callable[[MieleDevice], list[AppDescription]],
    entity: Callable[[MieleCoordinator, str, AppDescription], _AppEntity],
) -> None:
    coordinator = entry.runtime_data
    known: set[tuple[str, str]] = set()

    @callback
    def _add() -> None:
        new = []
        for fab, dev in coordinator.devices.items():
            if dev.app is None:
                continue
            for description in descriptions(dev):
                if (fab, description.key) not in known:
                    known.add((fab, description.key))
                    new.append(entity(coordinator, fab, description))
        if new:
            async_add_entities(new)

    entry.async_on_unload(coordinator.async_add_listener(_add))
    _add()


class _AppSetting(_AppEntity):
    """A setting of the appliance that can be changed from here."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # The read-only sensor of the same setting, registered by an earlier version, goes away.
        registry = er.async_get(self.hass)
        unique_id = f"{self._fab}_{_sensor_key(self._description.setting)}"
        if entity_id := registry.async_get_entity_id("sensor", DOMAIN, unique_id):
            registry.async_remove(entity_id)

    @property
    def available(self) -> bool:
        return super().available and writable(self.device.app.settings.get(self._description.setting))

    @property
    def item(self) -> Value:
        return self.device.app.settings[self._description.setting]

    async def _write(self, value: Any) -> None:
        mappi = self.coordinator.mappi
        try:
            if mappi is None:
                raise MappiError("not logged in")
            await mappi.write_setting(self._fab, self._description.setting, value)
        except MappiError as err:
            raise HomeAssistantError(f"The setting was not changed: {err}") from err


class AppSwitch(_AppSetting, SwitchEntity):
    @property
    def is_on(self) -> bool | None:
        return self.item.value is True if self.available else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._write(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._write(False)


class AppNumber(_AppSetting, NumberEntity):
    def __init__(self, coordinator: MieleCoordinator, fab: str, description: AppDescription) -> None:
        super().__init__(coordinator, fab, description)
        self._attr_native_unit_of_measurement = description.unit
        item = self.item
        self._attr_native_min_value = item.minimum
        self._attr_native_max_value = item.maximum
        self._attr_native_step = item.step or 1

    @property
    def native_value(self) -> float | None:
        return self.item.value if self.available else None

    async def async_set_native_value(self, value: float) -> None:
        await self._write(int(round(value)))


class AppSelect(_AppSetting, SelectEntity):
    @property
    def _choices(self) -> dict[str, Any]:
        return setting_options(self.item, self.device.catalog)

    @property
    def options(self) -> list[str]:
        return list(self._choices) if self.available else []

    @property
    def current_option(self) -> str | None:
        if not self.available:
            return None
        current = self.item.value
        return next((text for text, value in self._choices.items() if value == current), None)

    async def async_select_option(self, option: str) -> None:
        await self._write(self._choices[option])


def async_add_app_switches(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _writable_descriptions(*_SWITCHES), AppSwitch)


def async_add_app_numbers(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _writable_descriptions(*_NUMBERS), AppNumber)


def async_add_app_selects(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _writable_descriptions(*_SELECTS), AppSelect)


def async_add_app_sensors(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _sensor_descriptions, _sensor)


def async_add_app_binary_sensors(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _binary_descriptions, AppBinarySensor)
