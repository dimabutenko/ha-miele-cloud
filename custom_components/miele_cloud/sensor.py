"""Sensors: status, program, phase, timing, progress, cycle history."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .app_entities import async_add_app_sensors
from .const import CYCLE_TYPES, DOMAIN, DRYING_TYPES, SPIN_TYPES, WATER_TYPES
from .coordinator import MieleConfigEntry, MieleCoordinator, MieleDevice
from .entity import MieleEntity, async_add_for_devices
from .mappi_model import number, running_consumption
from .model import START_SETTLE, STATUS_OPTIONS

PARALLEL_UPDATES = 0


def _end_time(dev: MieleDevice) -> datetime | None:
    if dev.state.status_raw not in (5, 6):
        return None
    return dev.tracker.end_estimate(dt_util.utcnow())


def _start_time(dev: MieleDevice) -> datetime | None:
    """Planned start of a delayed program."""
    if dev.state.start_in_min is None:
        return None
    return dev.tracker.planned_start


def _cycle_start(dev: MieleDevice) -> datetime | None:
    return dev.tracker.active["started_at"] if dev.tracker.active else None


def _remaining(dev: MieleDevice) -> int | None:
    return dev.state.remaining_min if dev.state.status_raw in (5, 6, 4, 3) else 0


def _progress(dev: MieleDevice) -> float | None:
    return dev.tracker.progress(dev.state, dt_util.utcnow())[0]


def _elapsed(dev: MieleDevice) -> float | None:
    elapsed = dev.tracker.elapsed_min(dt_util.utcnow())
    return round(elapsed, 1) if elapsed is not None else None


def _current(dev: MieleDevice, metric: str) -> float | None:
    """What the running program has used so far."""
    if not dev.tracker.is_active or dev.app is None:
        return None
    started = dev.tracker.active.get("started_at")
    if started and dt_util.utcnow() - started < START_SETTLE:
        # may still be the figure of the previous cycle
        return None
    return running_consumption(dev.app)[metric]


def _twindos_level(dev: MieleDevice, number_: int) -> Any:
    return number(dev.app.settings, 479 + number_) if dev.app else None


def _forecast(value: float | None) -> float | None:
    """The forecast as a fraction, as the attribute has it."""
    return None if value is None else value / 100


def _total(dev: MieleDevice, key: str) -> Any:
    return dev.tracker.totals.get(key)


def _runtime_hours(dev: MieleDevice) -> float:
    """What the integration counted plus the initial value typed in."""
    return round(dev.tracker.totals["runtime_min"] / 60 + dev.offsets.get("runtime_h", 0.0), 2)


def _consumption_total(dev: MieleDevice, key: str, offset_key: str) -> float | None:
    counted = dev.tracker.totals.get(key)
    offset = dev.offsets.get(offset_key, 0.0)
    if counted is None and not offset:
        return None  # nothing known: unknown, not 0
    return round((counted or 0.0) + offset, 3)


def _cycle_stats(dev: MieleDevice) -> dict[str, Any]:
    """Averages over the recorded cycles and the same per program (most used first)."""
    return {**dev.tracker.averages(), "recorded_cycles": len(dev.tracker.finished), "by_program": dev.tracker.program_stats()}


def _last(dev: MieleDevice, key: str) -> Any:
    return dev.tracker.finished[-1].get(key) if dev.tracker.finished else None


@dataclass(frozen=True, kw_only=True)
class MieleSensorDescription(SensorEntityDescription):
    value_fn: Callable[[MieleDevice], Any]
    attrs_fn: Callable[[MieleDevice], dict[str, Any]] | None = None
    types: set[int] | None = None  # None = every device type
    stored: bool = False  # counted by the integration: shown also while the appliance is silent
    # Timestamps jitter by seconds between pushes; ignore moves below this.
    hysteresis: timedelta | None = None


SENSORS: tuple[MieleSensorDescription, ...] = (
    MieleSensorDescription(
        key="status",
        translation_key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_OPTIONS,
        value_fn=lambda d: d.state.status_key,
        attrs_fn=lambda d: {"status_raw": d.state.status_raw},
    ),
    MieleSensorDescription(
        key="program",
        translation_key="program",
        value_fn=lambda d: d.state.program,
        # `program_key` is the stable English key (the state may be localised).
        attrs_fn=lambda d: {
            "program_id": d.state.program_id,
            "program_key": d.state.program_key,
        },
    ),
    MieleSensorDescription(
        key="program_phase",
        translation_key="program_phase",
        value_fn=lambda d: d.state.phase,
        attrs_fn=lambda d: {
            "phase_id": d.state.phase_raw,
            "phase_key": d.state.phase_key,
        },
    ),
    MieleSensorDescription(
        key="remaining_time",
        translation_key="remaining_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        value_fn=_remaining,
    ),
    MieleSensorDescription(
        key="end_time",
        translation_key="end_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_end_time,
        hysteresis=timedelta(seconds=60),
    ),
    MieleSensorDescription(
        key="start_time",
        translation_key="start_time",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_start_time,
        hysteresis=timedelta(seconds=60),
    ),
    MieleSensorDescription(
        key="elapsed",
        translation_key="elapsed",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=_elapsed,
    ),
    MieleSensorDescription(
        key="progress",
        translation_key="progress",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_progress,
        attrs_fn=lambda d: d.tracker.attributes(d.state, dt_util.utcnow()),
    ),
    MieleSensorDescription(
        key="cycle_start",
        translation_key="cycle_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_cycle_start,
        attrs_fn=lambda d: {
            "start_source": d.tracker.active["start_source"] if d.tracker.active else None
        },
    ),
    MieleSensorDescription(
        key="spin_speed",
        translation_key="spin_speed",
        native_unit_of_measurement="rpm",
        value_fn=lambda d: d.state.spin_speed,
        types=SPIN_TYPES,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MieleSensorDescription(
        key="drying_step",
        translation_key="drying_step",
        value_fn=lambda d: d.state.drying_step,
        types=DRYING_TYPES,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MieleSensorDescription(
        key="last_cycle_program",
        stored=True,
        translation_key="last_cycle_program",
        value_fn=lambda d: _last(d, "program"),
        attrs_fn=lambda d: {
            "program_id": _last(d, "program_id"),
            "start_source": _last(d, "start_source"),
            "end_source": _last(d, "end_source"),
            "duration_minutes": _last(d, "duration_min"),
            "history": [
                {
                    "program": i["program"],
                    "start": i["start"].isoformat() if i.get("start") else None,
                    "end": i["end"].isoformat() if i.get("end") else None,
                    "duration_minutes": i.get("duration_min"),
                    "water_l": i.get("water_l"),
                    "energy_kwh": i.get("energy_kwh"),
                }
                for i in reversed(d.tracker.finished[-5:])
            ],
        },
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="last_cycle_start",
        stored=True,
        translation_key="last_cycle_start",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: _last(d, "start"),
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="last_cycle_end",
        stored=True,
        translation_key="last_cycle_end",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda d: _last(d, "end"),
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="last_cycle_energy",
        stored=True,
        translation_key="last_cycle_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda d: _last(d, "energy_kwh"),
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="last_cycle_water",
        stored=True,
        translation_key="last_cycle_water",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_display_precision=1,
        value_fn=lambda d: _last(d, "water_l"),
        types=WATER_TYPES,
    ),
    MieleSensorDescription(
        key="last_cycle_duration",
        stored=True,
        translation_key="last_cycle_duration",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda d: _last(d, "duration_min"),
        types=CYCLE_TYPES,
    ),
    # Lifetime counters (total_increasing): they feed Home Assistant's long-term statistics, so
    # a statistics graph with `change` per 5 minutes / hour / day shows what each cycle used,
    # and the Energy dashboard can take `energy_total` as an individual device.
    MieleSensorDescription(
        key="runtime_total",
        stored=True,
        translation_key="runtime_total",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        value_fn=_runtime_hours,
        attrs_fn=_cycle_stats,
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="energy_total",
        stored=True,
        translation_key="energy_total",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda d: _consumption_total(d, "energy_kwh", "energy_kwh"),
        types=CYCLE_TYPES,  # unknown until consumption is reported
    ),
    MieleSensorDescription(
        key="water_total",
        stored=True,
        translation_key="water_total",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        value_fn=lambda d: _consumption_total(d, "water_l", "water_l"),
        types=WATER_TYPES,
    ),
    # The running program's consumption so far. The values are calculated by the appliance, not
    # measured; no state class on purpose: they start from 0 with every program, the totals are
    # counted elsewhere.
    MieleSensorDescription(
        key="current_energy",
        translation_key="current_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda d: _current(d, "energy_kwh"),
        attrs_fn=lambda d: {"forecast": _forecast(d.state.energy_forecast)},
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="current_water",
        translation_key="current_water",
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.LITERS,
        suggested_display_precision=1,
        value_fn=lambda d: _current(d, "water_l"),
        attrs_fn=lambda d: {"forecast": _forecast(d.state.water_forecast)},
        types=WATER_TYPES,
    ),
    MieleSensorDescription(
        key="energy_forecast",
        translation_key="energy_forecast",
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda d: d.state.energy_forecast,
        types=CYCLE_TYPES,
    ),
    MieleSensorDescription(
        key="water_forecast",
        translation_key="water_forecast",
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda d: d.state.water_forecast,
        types=WATER_TYPES,
    ),
    MieleSensorDescription(
        key="twindos_1_level",
        translation_key="twindos_1_level",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: _twindos_level(d, 1),
        types=SPIN_TYPES,
    ),
    MieleSensorDescription(
        key="twindos_2_level",
        translation_key="twindos_2_level",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: _twindos_level(d, 2),
        types=SPIN_TYPES,
    ),
    MieleSensorDescription(
        key="target_temperature",
        translation_key="target_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        value_fn=lambda d: d.state.target_temp,
        types=SPIN_TYPES,
    ),
)


class MieleSensor(MieleEntity, SensorEntity):
    entity_description: MieleSensorDescription

    def __init__(
        self,
        coordinator: MieleCoordinator,
        fab: str,
        description: MieleSensorDescription,
    ) -> None:
        super().__init__(coordinator, fab, description.key)
        self.entity_description = description
        self._live = not description.stored
        self._last_ts: datetime | None = None

    @property
    def native_value(self) -> Any:
        value = self.entity_description.value_fn(self.device)
        if self.entity_description.key == "last_cycle_program":
            value = self.coordinator.program_label(_last(self.device, "program_id"), value)
        hyst = self.entity_description.hysteresis
        if hyst is not None and isinstance(value, datetime):
            if self._last_ts is not None and abs(value - self._last_ts) <= hyst:
                return self._last_ts
            self._last_ts = value
        elif hyst is not None:
            self._last_ts = None
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.device) if fn else None


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MieleConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    registry = er.async_get(hass)

    def replaced(fab: str, key: str) -> bool:
        """A TwinDos level that the number of the app API already shows."""
        setting = {"twindos_1_level": 480, "twindos_2_level": 481}.get(key)
        return (
            setting is not None
            and registry.async_get_entity_id("number", DOMAIN, f"{fab}_app_set_{setting}") is not None
        )

    def factory(coordinator: MieleCoordinator, dev: MieleDevice) -> list[MieleSensor]:
        return [
            MieleSensor(coordinator, dev.fab, desc)
            for desc in SENSORS
            if (desc.types is None or dev.type_raw in desc.types) and not replaced(dev.fab, desc.key)
        ]

    async_add_for_devices(hass, entry, async_add_entities, factory)
    async_add_app_sensors(entry, async_add_entities)
