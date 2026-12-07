"""Entities of the second source (the Miele app API).

They appear once the app API has delivered what they show, and depend on nothing but that source.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import time
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.number import NumberEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.time import TimeEntity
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
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, DRYING_TYPES, SPIN_TYPES
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity, write_error
from .mappi_api import MappiError
from .mappi_model import (
    EXTRAS,
    FINISH_AT,
    NUMBER_SETTINGS,
    PROGRAM_PATH,
    START_AT,
    START_MODE,
    START_MODES,
    SELECT_SETTINGS,
    SWITCH_SETTINGS,
    Value,
    armed,
    catalog_name,
    consumption_total,
    message_text,
    number,
    parameter_path,
    program_options,
    setting_options,
    start_seconds,
    start_time,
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


# Settings whose read-only sensor has its own name in the translations (`app_setting_<id>`).
SETTING_NAMES = frozenset({
    16, 99, 187, 188, 191, 216, 217, 237, 267, 268, 275, 288, 289, 292, 315, 316, 324, 326,
    341, 350, 406, 415, 444, 445, 446, 447, 452, 454, 456, 458, 459, 460, 461, 466, 480, 481,
    489, 520, 540, 544, 545, 546, 548, 550, 564, 566, 618, 619, 622, 626, 627, 639, 674, 682,
    698, 699, 708, 710, 730, 731, 760, 786, 891, 1050,
})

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
                # A setting without a name of ours keeps Miele's.
                translation_key=f"app_setting_{ident}" if ident in SETTING_NAMES else "app_setting",
                placeholders=None if ident in SETTING_NAMES
                else {"name": f"{item.name.strip()} ({ident})" if item.name else str(ident)},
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
        language = self.device.catalog or self.coordinator.hass.config.language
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
            raise write_error("setting_not_changed", err) from err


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


# ------------------------------------------------------------- program control
# Program parameters with a control of their own. The read-only sensors stay: they show what runs.
_PROGRAM_SWITCHES = (46, 341, 669, 670, *EXTRAS)
_PROGRAM_SELECTS = (47, 118, 292, 294, 323, 668)


def _program_parameters(d: MieleDevice) -> set[int]:
    """Every parameter any program of the appliance has."""
    found = set(d.app.program.parameters)
    for operation in d.app.operations.values():
        found.update(operation.parameters)
    return found


def _program_descriptions(prefix: str, ids: tuple[int, ...]):
    def _descriptions(d: MieleDevice) -> list[AppDescription]:
        found = _program_parameters(d)
        return [
            AppDescription(key=f"{prefix}_{ident}", value=_parameter, exists=lambda d: True, setting=ident)
            for ident in ids
            if ident in found
        ]

    return _descriptions


class _AppControl(_AppEntity):
    """Part of the program selection: usable only while remote start is armed on the appliance."""

    @property
    def available(self) -> bool:
        return super().available and armed(self.device.app.program)

    async def _write(self, *writes: tuple[str, Any]) -> None:
        mappi = self.coordinator.mappi
        try:
            if mappi is None:
                raise MappiError("not logged in")
            for path, value in writes:
                await mappi.write_control(self._fab, path, value)
        except MappiError as err:
            raise write_error("program_not_changed", err) from err


class AppProgramSelect(_AppControl, SelectEntity):
    @property
    def _choices(self) -> dict[str, int]:
        return program_options(self.device.app.operations, self.device.catalog)

    @property
    def available(self) -> bool:
        return super().available and bool(self.device.app.operations)

    @property
    def options(self) -> list[str]:
        return list(self._choices) if self.available else []

    @property
    def current_option(self) -> str | None:
        if not self.available:
            return None
        current = self.device.app.program.id
        return next((text for text, ident in self._choices.items() if ident == current), None)

    async def async_select_option(self, option: str) -> None:
        await self._write((PROGRAM_PATH, self._choices[option]))


class _AppParameter(_AppControl):
    """One option of the selected program; unavailable when the program does not let it be changed."""

    @property
    def available(self) -> bool:
        return super().available and writable(self.item)

    @property
    def item(self) -> Value | None:
        return self.device.app.program.parameters.get(self._description.setting)

    async def _set(self, value: Any) -> None:
        await self._write((parameter_path(self._description.setting), value))


class AppParameterSwitch(_AppParameter, SwitchEntity):
    def __init__(self, coordinator: MieleCoordinator, fab: str, description: AppDescription) -> None:
        super().__init__(coordinator, fab, description)
        # The washer calls some extras differently: the same wording as in the "extras" sensor.
        ident = description.setting
        if self.device.type_raw in SPIN_TYPES and catalog_name("extra_washer", ident, "en"):
            self._attr_translation_key = f"{description.key}_washer"

    @property
    def is_on(self) -> bool | None:
        return self.item.value is True if self.available else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)


class AppParameterSelect(_AppParameter, SelectEntity):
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
        await self._set(self._choices[option])


def _start_modes(item: Value | None) -> dict[str, str]:
    """{option: value of parameter 395} the program offers."""
    offered = {value for value, _ in item.choices} if item else set()
    return {key: value for key, value in START_MODES.items() if value in offered}


class AppStartMode(_AppParameter, SelectEntity):
    """Delayed start: off, by start time or by finish time."""

    @property
    def available(self) -> bool:
        return super().available and bool(_start_modes(self.item))

    @property
    def options(self) -> list[str]:
        return list(_start_modes(self.item)) if self.available else []

    @property
    def current_option(self) -> str | None:
        if not self.available:
            return None
        return next((k for k, v in _start_modes(self.item).items() if v == self.item.value), None)

    async def async_select_option(self, option: str) -> None:
        await self._set(_start_modes(self.item)[option])


class AppStartTime(_AppParameter, TimeEntity):
    """When to start, or to be finished, as a time of day within the next 24 hours."""

    @property
    def _mode(self) -> tuple[str | None, Value | None]:
        wanted = START_MODES["start_at" if self._description.setting == START_AT else "finish_at"]
        item = self.device.app.program.parameters.get(START_MODE)
        return (wanted, item) if wanted in _start_modes(item).values() else (None, None)

    @property
    def native_value(self) -> time | None:
        if not self.available:
            return None
        wanted, mode = self._mode
        # Without a delay the appliance reports the earliest possible time: that is not a choice.
        chosen = mode.value == wanted if mode else self.item.value != self.item.minimum
        return start_time(self.item, dt_util.get_default_time_zone()) if chosen else None

    async def async_set_value(self, value: time) -> None:
        seconds = start_seconds(self.item, value, dt_util.get_default_time_zone())
        if seconds is None:
            raise write_error("start_time_out_of_range")
        writes = [(parameter_path(self._description.setting), seconds)]
        wanted, mode = self._mode
        if mode and mode.value != wanted:
            writes.insert(0, (parameter_path(START_MODE), wanted))
        await self._write(*writes)


def _program_select(d: MieleDevice) -> list[AppDescription]:
    if not d.app.operations:
        return []
    return [AppDescription(key="app_program_select", value=_parameter, exists=lambda d: True)]


def _single(key: str, ident: int):
    def _descriptions(d: MieleDevice) -> list[AppDescription]:
        if ident not in _program_parameters(d):
            return []
        return [AppDescription(key=key, value=_parameter, exists=lambda d: True, setting=ident)]

    return _descriptions


def async_add_app_times(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _single("app_start_at", START_AT), AppStartTime)
    _async_add(entry, add, _single("app_finish_at", FINISH_AT), AppStartTime)


def async_add_app_switches(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _writable_descriptions(*_SWITCHES), AppSwitch)
    _async_add(entry, add, _program_descriptions("app_option", _PROGRAM_SWITCHES), AppParameterSwitch)


def async_add_app_numbers(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _writable_descriptions(*_NUMBERS), AppNumber)


def async_add_app_selects(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _writable_descriptions(*_SELECTS), AppSelect)
    _async_add(entry, add, _program_select, AppProgramSelect)
    _async_add(entry, add, _program_descriptions("app_option", _PROGRAM_SELECTS), AppParameterSelect)
    _async_add(entry, add, _single("app_start_mode", START_MODE), AppStartMode)


def async_add_app_sensors(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _sensor_descriptions, _sensor)


def async_add_app_binary_sensors(entry: MieleConfigEntry, add: AddConfigEntryEntitiesCallback) -> None:
    _async_add(entry, add, _binary_descriptions, AppBinarySensor)
