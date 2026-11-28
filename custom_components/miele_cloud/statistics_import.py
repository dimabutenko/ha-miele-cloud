"""Long-term statistics with the real time of each cycle (external statistics).

The lifetime counters (`*_total` sensors) are recorded by Home Assistant when their value
changes, so a cycle that the cloud reports late, or one that happened while Home Assistant was
down, would land on the hour it was *noticed*. This module writes the same counters as external
statistics, bucketed by the hour each cycle *ended*, from a ledger the tracker keeps. It is
idempotent: the whole ledger is written again whenever it changes, rows with the same start are
overwritten.

Statistic ids: `miele_cloud:<serial>_cycles|runtime|energy|water`. Use them in a statistics graph
or in the Energy dashboard (individual devices) next to or instead of the `*_total` sensors.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# ledger metric -> (id suffix, label, unit, unit class, factor from the ledger unit)
METRICS: dict[str, tuple[str, str, str, str | None, float]] = {
    "cycles": ("cycles", "Cycles", "cycles", None, 1.0),
    "runtime_min": ("runtime", "Running time", "h", "duration", 1 / 60),
    "energy_kwh": ("energy", "Energy", "kWh", "energy", 1.0),
    "water_l": ("water", "Water", "L", "volume", 1.0),
}


def statistic_id(serial: str, metric: str) -> str:
    return f"{DOMAIN}:{serial}_{METRICS[metric][0]}"


def cumulative_rows(hours: dict[str, float], factor: float) -> list[tuple[datetime, float]]:
    """Hour buckets -> (hour start, cumulative sum), oldest first."""
    rows: list[tuple[datetime, float]] = []
    total = 0.0
    for iso in sorted(hours):
        total += hours[iso] * factor
        rows.append((datetime.fromisoformat(iso), round(total, 3)))
    return rows


def async_import_statistics(
    hass: HomeAssistant, serial: str, device_name: str, ledger: dict[str, dict[str, float]]
) -> None:
    try:
        from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
        from homeassistant.components.recorder.statistics import async_add_external_statistics
    except ImportError:  # no recorder: nothing to write to
        return

    for metric, (_, label, unit, unit_class, factor) in METRICS.items():
        hours = ledger.get(metric)
        if not hours:
            continue
        rows = [
            StatisticData(start=start, state=total, sum=total)
            for start, total in cumulative_rows(hours, factor)
        ]
        meta: Any = StatisticMetaData(
            has_mean=False,
            has_sum=True,
            name=f"Miele {device_name} {serial[-4:]} {label}",
            source=DOMAIN,
            statistic_id=statistic_id(serial, metric),
            unit_of_measurement=unit,
        )
        meta["unit_class"] = unit_class  # required by newer Home Assistant, ignored by older
        try:
            async_add_external_statistics(hass, meta, rows)
        except Exception:  # noqa: BLE001 - statistics must never break the integration
            _LOGGER.warning("Could not import %s statistics for %s", metric, serial, exc_info=True)
