"""Pure parsing and cycle-tracking logic (no Home Assistant imports, unit-testable)."""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

# state.status.value_raw -> translation key
STATUS_KEYS: dict[int, str] = {
    1: "off",
    2: "on",
    3: "programmed",
    4: "waiting_to_start",
    5: "in_use",
    6: "pause",
    7: "end_of_cycle",
    8: "failure",
    9: "interrupted",
    10: "idle",
    11: "rinse_hold",
    12: "service",
    13: "superfreezing",
    14: "supercooling",
    15: "superheating",
    146: "supercooling_superfreezing",
    255: "not_connected",
}
STATUS_OPTIONS = list(STATUS_KEYS.values())

STATUS_END = 7
# A paused or interrupted cycle is still the same cycle.
CYCLE_STATUSES = {5, 6, 9, 11}
WAITING_STATUSES = {3, 4}

# Figures of consumption at the start of a cycle may still be those of the previous one.
START_SETTLE = timedelta(minutes=5)
TOTALS_VERSION = 2  # bump to rebuild totals and ledger from the history on the next load
MAX_FINISHED = 60
MAX_PHASES = 40
MAX_ADJUSTMENTS = 20
MIN_CYCLE_MINUTES = 3  # shorter "cycles" are button presses, not programs
MAX_GAP = timedelta(minutes=3)  # downtime after which a start can no longer be trusted


def hm_to_minutes(value: Any) -> int | None:
    """Convert Miele's [hours, minutes] pair to minutes."""
    if (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(x, int) and not isinstance(x, bool) for x in value)
    ):
        return value[0] * 60 + value[1]
    return None


def _localized(obj: Any) -> str | None:
    if isinstance(obj, dict):
        val = obj.get("value_localized")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _raw(obj: Any) -> int | None:
    if isinstance(obj, dict):
        val = obj.get("value_raw")
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


@dataclass(frozen=True)
class DeviceState:
    """Parsed `state` object."""

    status_raw: int | None
    program_id: int | None
    program: str | None
    phase_raw: int | None
    phase: str | None
    remaining_min: int | None
    start_in_min: int | None
    elapsed_min: int | None
    door_open: bool | None
    failure: bool | None
    info: bool | None
    full_remote_control: bool | None
    mobile_start: bool | None
    spin_speed: int | None
    drying_step: str | None
    eco: dict[str, Any] | None
    # The English names the stream delivers, kept when the displayed names are localised:
    # they are what the `program_key` / `phase_key` attributes are made of.
    program_en: str | None = None
    phase_en: str | None = None
    # The temperature selected for the program (not a measured one), in degrees Celsius.
    target_temp: float | None = None
    # The measured temperature (washers and dryers report none), and a few more fields the API has.
    temperature_c: float | None = None
    program_type: str | None = None
    drying_step_raw: int | None = None
    program_type_raw: int | None = None
    smart_grid: bool | None = None

    @property
    def status_key(self) -> str | None:
        return STATUS_KEYS.get(self.status_raw) if self.status_raw is not None else None


def _target_temperature(raw: dict[str, Any]) -> float | None:
    """`targetTemperature` is a list of up to three entries in hundredths of a degree; -32768
    marks a missing value. Washers report the selected temperature here once a program is chosen."""
    return _temperature(raw, "targetTemperature")


def _temperature(raw: dict[str, Any], key: str) -> float | None:
    temps = raw.get(key)
    if isinstance(temps, dict):
        temps = [temps]
    if not isinstance(temps, list):
        return None
    for item in temps:
        value = item.get("value_raw") if isinstance(item, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value != -32768:
            return round(value / 100, 1)
    return None


def parse_state(raw: dict[str, Any] | None) -> DeviceState:
    raw = raw or {}
    program_id = _raw(raw.get("ProgramID"))
    program = _localized(raw.get("ProgramID"))
    if program is None and program_id:
        program = f"Program {program_id}"
    if program_id == 0:
        program_id = None
    phase_raw = _raw(raw.get("programPhase"))
    remote = raw.get("remoteEnable") if isinstance(raw.get("remoteEnable"), dict) else {}
    start_in = hm_to_minutes(raw.get("startTime"))
    return DeviceState(
        status_raw=_raw(raw.get("status")),
        program_id=program_id,
        program=program,
        phase_raw=phase_raw or None,
        phase=_localized(raw.get("programPhase")),
        remaining_min=hm_to_minutes(raw.get("remainingTime")),
        start_in_min=start_in if start_in else None,
        elapsed_min=hm_to_minutes(raw.get("elapsedTime")),
        door_open=raw.get("signalDoor") if isinstance(raw.get("signalDoor"), bool) else None,
        failure=raw.get("signalFailure") if isinstance(raw.get("signalFailure"), bool) else None,
        info=raw.get("signalInfo") if isinstance(raw.get("signalInfo"), bool) else None,
        full_remote_control=remote.get("fullRemoteControl"),
        mobile_start=remote.get("mobileStart"),
        spin_speed=_raw(raw.get("spinningSpeed")),
        drying_step=_localized(raw.get("dryingStep")),
        eco=raw.get("ecoFeedback") if isinstance(raw.get("ecoFeedback"), dict) else None,
        program_en=program,
        phase_en=_localized(raw.get("programPhase")),
        target_temp=_target_temperature(raw),
        temperature_c=_temperature(raw, "temperature"),
        program_type=_localized(raw.get("programType")),
        drying_step_raw=_raw(raw.get("dryingStep")),
        program_type_raw=_raw(raw.get("programType")),
        smart_grid=remote.get("smartGrid") if isinstance(remote.get("smartGrid"), bool) else None,
    )


def snake(value: str | None) -> str | None:
    """"Main wash" -> "main_wash": a stable key for dashboards and cards."""
    if not value:
        return None
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or None


def learn_names(raw_state: dict[str, Any] | None) -> tuple[tuple[int, str] | None, tuple[int, str] | None]:
    """Return ((program_id, name), (phase_id, name)) from a localised raw state."""
    raw_state = raw_state or {}
    prog = phase = None
    pid, pname = _raw(raw_state.get("ProgramID")), _localized(raw_state.get("ProgramID"))
    if pid and pname:
        prog = (pid, pname)
    fid, fname = _raw(raw_state.get("programPhase")), _localized(raw_state.get("programPhase"))
    if fid and fname:
        phase = (fid, fname)
    return prog, phase


def parse_last_used(raw: Any) -> list[dict[str, Any]]:
    """Normalise `lastUsedPrograms` (newest first)."""
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        prog = item.get("ProgramID") or item.get("programId")
        water = item.get("waterConsumption")
        energy = item.get("energyConsumption")
        out.append(
            {
                "program_id": _raw(prog),
                "program": _localized(prog),
                "start": _parse_dt(item.get("startAt")),
                "end": _parse_dt(item.get("endAt")),
                "water_l": water.get("value") if isinstance(water, dict) else None,
                "energy_kwh": energy.get("value") if isinstance(energy, dict) else None,
            }
        )
    return out


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ---------------------------------------------------------------- persistence
_DT_KEYS = {
    "started_at", "remaining_changed_at", "start", "end", "at", "last_seen", "planned_start",
    "zero_since", "released_at", "finished_at", "cooling_since", "zero_at",
}


def _to_json(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _to_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_json(v) for v in obj]
    return obj


def _from_json(obj: Any, key: str | None = None) -> Any:
    if isinstance(obj, str) and key in _DT_KEYS:
        return _parse_dt(obj)
    if isinstance(obj, dict):
        return {k: _from_json(v, k) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_from_json(v, key) for v in obj]
    return obj


def is_cooling(st: DeviceState) -> bool:
    """A dryer keeps cooling the laundry after the remaining time has reached 0:00 (phase
    "Comfort cooling" and the like) and does not release the door before it is done."""
    return "cooling" in (st.phase_en or "").lower()


def phase_in_cycle(status_raw: int | None) -> bool:
    """True while the appliance is in a cycle (in use, pause, end of program): only then a phase is a step of a cycle.
    Waiting states such as "Start Automatically" (status 3, program selected) are not announced as unknown steps."""
    return status_raw in (5, 6, 7)


def is_anti_crease(st: DeviceState) -> bool:
    """The crease guard after a dryer's (or a washer's) program: the drum turns now and then until
    the user confirms on the appliance. It is a phase the API reports ("Finish • Anti-crease")."""
    return "crease" in (st.phase_en or "").lower()


# ---------------------------------------------------------------- cycle tracker
class CycleTracker:
    """Remembers when programs start and end and estimates progress / end time.

    The API has neither the start time nor the total duration of a running
    program and `elapsedTime` is empty on the new generation. So:

    * the start is the moment the status turns to "running" (kept in storage, so
      a Home Assistant restart does not lose it);
    * finished cycles are kept as a history (the cloud history is empty for
      dryers) and, for washers, corrected with the server-side start/end;
    * the typical duration of a program (median of past runs) fills the gaps
      when a cycle was already running and nothing is known about its start.
    """

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        data = _from_json(data or {})
        self.active: dict[str, Any] | None = data.get("active")
        self.finished: list[dict[str, Any]] = data.get("finished") or []
        self.last_status: int | None = data.get("last_status")
        self.last_seen: datetime | None = data.get("last_seen")
        self.planned_start: datetime | None = data.get("planned_start")
        # Lifetime counters for total_increasing sensors. `None` for energy/water until the
        # cloud delivers the first value (dryers get none), so such a sensor stays unknown
        # instead of showing a meaningless 0.
        if data.get("totals_version") != TOTALS_VERSION:
            # Counters of an older version may contain bookings of what are not cycles (entries of a
            # few seconds merged into real cycles): drop those records and count again.
            self.finished = [
                r for r in self.finished
                if r.get("duration_min") is None or r["duration_min"] >= MIN_CYCLE_MINUTES
            ]
            data = {k: v for k, v in data.items() if k not in ("totals", "ledger")}
        self.totals: dict[str, Any] = data.get("totals") or self._backfill_totals()
        # What was consumed, hour by hour (UTC hour start -> amount): the source of the long-term
        # statistics imported into Home Assistant with the real time of each cycle. Kept
        # separately from the (capped) cycle history so old hours are never lost.
        self.ledger: dict[str, dict[str, float]] = data.get("ledger") or self._backfill_ledger()
        self.ledger_dirty = True  # imported once after every start
        # Events for dashboards and automations, drained by the coordinator.
        self.events: list[tuple[str, dict[str, Any]]] = []

    def to_dict(self) -> dict[str, Any]:
        return _to_json(
            {
                "active": self.active,
                "finished": self.finished[-MAX_FINISHED:],
                "last_status": self.last_status,
                "last_seen": self.last_seen,
                "planned_start": self.planned_start,
                "totals": self.totals,
                "totals_version": TOTALS_VERSION,
                "ledger": self.ledger,
            }
        )

    # ----------------------------------------------------------------- totals
    def _backfill_totals(self) -> dict[str, Any]:
        """Totals for storage written before they existed: sum what the history holds."""
        totals: dict[str, Any] = {"cycles": 0, "runtime_min": 0.0, "energy_kwh": None, "water_l": None}
        for rec in self.finished:
            totals["cycles"] += 1
            minutes = rec.get("duration_min") or 0.0
            totals["runtime_min"] += minutes
            rec["counted_min"] = minutes
            for key, ckey in (("energy_kwh", "counted_energy"), ("water_l", "counted_water")):
                if rec.get(key) is not None:
                    totals[key] = (totals[key] or 0.0) + rec[key]
                    rec[ckey] = rec[key]
        totals["runtime_min"] = round(totals["runtime_min"], 1)
        return totals

    def _backfill_ledger(self) -> dict[str, dict[str, float]]:
        ledger: dict[str, dict[str, float]] = {}
        for rec in self.finished:
            when = rec.get("end")
            if not isinstance(when, datetime):
                continue
            hour = when.replace(minute=0, second=0, microsecond=0).isoformat()
            for metric, value in (
                ("cycles", 1.0),
                ("runtime_min", rec.get("duration_min")),
                ("energy_kwh", rec.get("energy_kwh")),
                ("water_l", rec.get("water_l")),
            ):
                if value:
                    bucket = ledger.setdefault(metric, {})
                    bucket[hour] = round(bucket.get(hour, 0.0) + value, 3)
        return ledger

    def _ledger_add(self, metric: str, when: Any, delta: float) -> None:
        if not delta or not isinstance(when, datetime):
            return
        hour = when.replace(minute=0, second=0, microsecond=0).isoformat()
        bucket = self.ledger.setdefault(metric, {})
        bucket[hour] = round(bucket.get(hour, 0.0) + delta, 3)
        self.ledger_dirty = True

    def _book_cycle(self, rec: dict[str, Any]) -> None:
        """Count one finished cycle in the totals and in the hourly ledger."""
        self.totals["cycles"] += 1
        self._ledger_add("cycles", rec.get("end"), 1.0)

    def pop_events(self) -> list[tuple[str, dict[str, Any]]]:
        events, self.events = self.events, []
        return events

    def _event_payload(self, rec: dict[str, Any]) -> dict[str, Any]:
        def iso(v: Any) -> str | None:
            return v.isoformat() if isinstance(v, datetime) else None

        return {
            "program": rec.get("program"),
            "program_key": rec.get("program_key") or snake(rec.get("program")),
            "program_id": rec.get("program_id"),
            "started_at": iso(rec.get("start")),
            "ended_at": iso(rec.get("end")),
            "released_at": iso(rec.get("released_at")),
            "duration_minutes": rec.get("duration_min"),
            "program_minutes": rec.get("program_min"),
            "cooling_minutes": rec.get("cooling_min"),
            "program_ended_at": iso(rec.get("zero_at")),
            "start_source": rec.get("start_source"),
            "end_source": rec.get("end_source"),
            "first_estimate_minutes": rec.get("first_remaining_min"),
            "extensions": rec.get("extensions"),
            "energy_kwh": rec.get("energy_kwh"),
            "water_l": rec.get("water_l"),
            "phases": [
                {"phase": p.get("name") or p.get("phase"), "at": iso(p.get("at"))}
                for p in (rec.get("phases") or [])
            ],
        }

    def _count_runtime(self, rec: dict[str, Any], minutes: float | None) -> None:
        """Add the (never negative) change of a record's duration to the lifetime runtime."""
        if minutes is None:
            return
        counted = rec.get("counted_min") or 0.0
        if minutes > counted:
            self.totals["runtime_min"] = round(self.totals["runtime_min"] + minutes - counted, 1)
            self._ledger_add("runtime_min", rec.get("end"), minutes - counted)
            rec["counted_min"] = minutes

    def _count_consumption(self, rec: dict[str, Any], when: datetime | None = None) -> None:
        """Lifetime counters only ever grow: a total_increasing sensor that dips would be
        read by Home Assistant as a meter reset and booked as consumption."""
        for key, ckey in (("energy_kwh", "counted_energy"), ("water_l", "counted_water")):
            value = rec.get(key)
            if value is None:
                continue
            counted = rec.get(ckey) or 0.0
            if self.totals[key] is None:
                self.totals[key] = 0.0
            if value > counted:
                self.totals[key] = round(self.totals[key] + value - counted, 3)
                self._ledger_add(key, when or rec.get("end"), value - counted)
                rec[ckey] = value

    # ---------------------------------------------- consumption while running
    def _settled(self, now: datetime) -> bool:
        if not self.active:
            return False
        started = self.active.get("started_at")
        return started is None or now - started >= START_SETTLE

    def count_running(self, values: dict[str, float | None], now: datetime) -> bool:
        """Count what the running program has used so far (`energy_kwh`, `water_l`)."""
        if not self._settled(now):
            return False
        a = self.active
        grown = False
        for key, value in values.items():
            if value is not None and (a.get(key) is None or value > a[key]):
                a[key] = value
                grown = True
        if grown:
            self._count_consumption(a, now)
        return grown

    def count_statistics(self, stats: dict[str, list[float]], now: datetime) -> bool:
        """Top the last cycle up with the appliance's own figure for it.

        `stats` is {metric: [lifetime total, last cycle]}. While a cycle runs they still describe
        the one before, and are remembered; once they differ after the cycle, they are its own."""
        if self.active:
            if not self._settled(now):
                return False
            before = self.active.setdefault("app_before", {})
            new = [k for k in stats if k not in before]
            before.update({k: list(stats[k]) for k in new})
            return bool(new)
        rec = self.finished[-1] if self.finished else None
        before = (rec or {}).get("app_before") or {}
        changed = False
        for key, pair in stats.items():
            if key not in before or list(pair) == before[key]:
                continue
            del before[key]
            if rec.get(key) is None or pair[1] > rec[key]:
                rec[key] = pair[1]
                self._count_consumption(rec, now)
            changed = True
        return changed

    def counted(self, offset_key: str) -> float:
        """What has been counted so far, in the unit of the `offset_key`
        (runtime_h / energy_kwh / water_l). The appliance's own reading minus this is the
        offset that makes the total equal the reading."""
        if offset_key == "runtime_h":
            return self.totals["runtime_min"] / 60
        return float(self.totals.get({"energy_kwh": "energy_kwh", "water_l": "water_l"}[offset_key]) or 0.0)

    def program_stats(self, limit: int = 12) -> dict[str, dict[str, Any]]:
        """Per program over the recorded cycles: count and averages."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for rec in self.finished:
            name = rec.get("program") or (f"Program {rec['program_id']}" if rec.get("program_id") else None)
            if name:
                groups.setdefault(name, []).append(rec)

        def avg(rows: list[dict[str, Any]], key: str, nd: int) -> float | None:
            vals = [r[key] for r in rows if r.get(key) is not None]
            return round(sum(vals) / len(vals), nd) if vals else None

        out = {
            name: {
                "cycles": len(rows),
                "avg_minutes": avg(rows, "duration_min", 1),
                "avg_energy_kwh": avg(rows, "energy_kwh", 2),
                "avg_water_l": avg(rows, "water_l", 1),
            }
            for name, rows in groups.items()
        }
        top = sorted(out.items(), key=lambda kv: -kv[1]["cycles"])[:limit]
        return dict(top)

    def averages(self) -> dict[str, float | None]:
        def avg(key: str, nd: int) -> float | None:
            vals = [r[key] for r in self.finished if r.get(key) is not None]
            return round(sum(vals) / len(vals), nd) if vals else None

        return {
            "avg_minutes": avg("duration_min", 1),
            "avg_energy_kwh": avg("energy_kwh", 2),
            "avg_water_l": avg("water_l", 1),
        }

    # ------------------------------------------------------------------ stats
    def typical_minutes(self, program_id: int | None) -> float | None:
        if program_id is None:
            return None
        durations = [
            r.get("program_min") or r["duration_min"]
            for r in self.finished
            if r.get("program_id") == program_id
            and r.get("duration_min")
            and r["duration_min"] >= MIN_CYCLE_MINUTES
        ][-10:]
        return round(statistics.median(durations), 1) if durations else None

    @property
    def end_bias_s(self) -> float:
        """Median error of past end predictions (needs >= 3 samples)."""
        errors = [r["end_error_s"] for r in self.finished if r.get("end_error_s") is not None][-5:]
        if len(errors) < 3:
            return 0.0
        bias = statistics.median(errors)
        return bias if abs(bias) <= 600 else 0.0

    @property
    def is_active(self) -> bool:
        return self.active is not None

    @property
    def program_ended(self) -> bool:
        """The remaining time reached zero; the appliance may still report "in use"."""
        return bool(self.active and self.active.get("zero_since"))

    def is_finished(self, st: DeviceState) -> bool:
        """The cycle is really over: the status says "end of program", or the remaining time has
        reached zero and the appliance is not cooling the laundry any more (a dryer is not
        finished while it cools: the door stays locked)."""
        return st.status_raw == STATUS_END or bool(self.active and self.active.get("finished_at"))

    def is_running(self, st: DeviceState) -> bool:
        return st.status_raw == 5 and not self.is_finished(st)

    # ----------------------------------------------------------------- update
    def touch(self, now: datetime) -> None:
        """Heartbeat: we were listening at `now` (any SSE event, ping or poll).

        An idle appliance sends no state events for hours, so `last_seen` must
        not depend on state changes, or the next start would look "late".
        """
        self.last_seen = now

    def update(self, st: DeviceState, now: datetime) -> bool:
        """Feed a new state. Returns True when the persisted data changed."""
        before = (self.last_status, self.is_active, len(self.finished))
        in_cycle = st.status_raw in CYCLE_STATUSES
        known_idle = self.last_status is not None and self.last_status not in CYCLE_STATUSES
        gap = (now - self.last_seen) if self.last_seen else None

        if self.active and st.status_raw == STATUS_END and not self.active.get("finished_at"):
            self.active["finished_at"] = now  # "end of program" is the real end
        if self.active and (
            not in_cycle
            or (
                st.program_id
                and self.active["program_id"]
                and st.program_id != self.active["program_id"]
            )
        ):
            self._close(now, late=gap is not None and gap > MAX_GAP)
        if in_cycle and not self.active:
            self._open(st, now, known_idle, gap)
        if self.active and in_cycle:
            self._track(st, now)

        if st.status_raw in WAITING_STATUSES and st.start_in_min:
            self.planned_start = now + timedelta(minutes=st.start_in_min)
        elif not in_cycle and st.status_raw not in WAITING_STATUSES:
            self.planned_start = None
        self.last_status, self.last_seen = st.status_raw, now
        return before != (self.last_status, self.is_active, len(self.finished)) or in_cycle

    def _open(self, st: DeviceState, now: datetime, known_idle: bool, gap: timedelta | None) -> None:
        typical = self.typical_minutes(st.program_id)
        rem = st.remaining_min
        estimate = (
            now - timedelta(minutes=max(typical - rem, 0.0))
            if typical is not None and rem is not None
            else None
        )
        if known_idle and (gap is None or gap <= MAX_GAP):
            started, source = now, "transition"
        elif known_idle and estimate is not None and self.last_seen and estimate >= self.last_seen:
            started, source = estimate, "estimated"  # started while Home Assistant was away
        elif known_idle:
            started, source = now, "late"
        elif estimate is not None:
            started, source = estimate, "estimated"  # first sight of a running cycle
        else:
            started, source = None, "unknown"
        for rec in self.finished:
            rec.pop("app_before", None)  # from now on the statistics may belong to this cycle
        self.active = {
            "program_id": st.program_id,
            "program": st.program,
            "started_at": started,
            "start_source": source,
            "first_remaining_min": rem,
            "remaining_min": rem,
            "remaining_changed_at": now,
            "last_positive": {"rem": rem, "at": now} if rem else None,
            "extensions": 0,
            "adjustments": [],
            "phases": [],
            # When the remaining time reached 0:00 after counting down. Dryers keep the
            # status "in use" for a long crease-guard phase after that, so this, not the
            # status change, is the real end of the program.
            "zero_since": None,
            # The real end: zero reached and not cooling any more (or status "end of program").
            "finished_at": None,
            "cooling_since": None,
            "program_key": snake(st.program_en),
        }

    def _track(self, st: DeviceState, now: datetime) -> None:
        a = self.active
        assert a is not None
        rem = st.remaining_min
        if rem is not None:
            if rem > 0:
                a["zero_since"] = None  # the program was extended (e.g. by moisture)
            elif a["zero_since"] is None and (a["first_remaining_min"] or a["last_positive"]):
                a["zero_since"] = now
        if rem is not None and rem != a["remaining_min"]:
            prev = a["remaining_min"]
            if prev is not None and rem > prev + 1:  # e.g. the dryer adds time by moisture
                a["extensions"] += 1
                a["adjustments"] = (
                    a["adjustments"] + [{"at": now, "from": prev, "to": rem}]
                )[-MAX_ADJUSTMENTS:]
            a["remaining_min"], a["remaining_changed_at"] = rem, now
            if not a["first_remaining_min"]:
                a["first_remaining_min"] = rem
            if rem > 0:
                a["last_positive"] = {"rem": rem, "at": now}
        if st.program and not a["program"]:
            a["program"] = st.program
        last_phase = a["phases"][-1]["phase"] if a["phases"] else None
        if st.phase_raw and st.phase_raw != last_phase:
            a["phases"] = (
                a["phases"] + [{"phase": st.phase_raw, "name": st.phase, "at": now}]
            )[-MAX_PHASES:]
        cooling = is_cooling(st)
        if cooling and a.get("cooling_since") is None:
            a["cooling_since"] = now
        if a["zero_since"] is None:
            a["finished_at"] = None  # extended again: not finished
        elif not cooling and a.get("finished_at") is None:
            a["finished_at"] = now

    def _close(self, now: datetime, late: bool = False) -> None:
        a, self.active = self.active, None
        assert a is not None
        end_source = "transition"
        if late and self.last_seen is not None:
            # The cycle ended while Home Assistant was away: use the last known
            # prediction, clipped to the time window we cannot see into.
            predicted = a["remaining_changed_at"] + timedelta(minutes=a["remaining_min"] or 0)
            now = min(max(predicted, self.last_seen), now)
            end_source = "late"
        released = now
        zero = a.get("zero_since")
        finished = a.get("finished_at")
        # The end of the cycle is the real end (after a dryer's cooling), not the later status
        # change (door opened); without it, the end of the program.
        end_ref = finished or zero
        if end_ref is not None and end_ref <= now and end_source == "transition":
            now, end_source = end_ref, ("finished" if finished else "zero")
        started = a["started_at"]
        duration = round((now - started).total_seconds() / 60, 1) if started else None
        if duration is not None and duration < MIN_CYCLE_MINUTES:
            return
        program_min = (
            round((zero - started).total_seconds() / 60, 1) if zero is not None and started and zero <= now else duration
        )
        cooling_start = a.get("cooling_since")
        cooling_min = (
            round((now - cooling_start).total_seconds() / 60, 1) if cooling_start and cooling_start <= now else None
        )
        error = None
        lp = a.get("last_positive")
        if lp and lp.get("rem") and end_source in ("transition", "zero", "finished"):
            predicted = lp["at"] + timedelta(minutes=lp["rem"])
            error = round(((zero or now) - predicted).total_seconds(), 1)
        self.finished.append(
            {
                "program_id": a["program_id"],
                "program": a["program"],
                "program_key": a.get("program_key"),
                "start": started,
                "end": now,
                "duration_min": duration,
                # the program (to remaining 0:00) and the cooling after it, parts of the duration
                "program_min": program_min,
                "cooling_min": cooling_min,
                "zero_at": zero,
                "first_remaining_min": a["first_remaining_min"],
                "extensions": a["extensions"],
                "phases": a["phases"],
                "start_source": a["start_source"],
                "end_source": end_source,
                "released_at": released,
                "end_error_s": error,
                # counted while it was running, if the appliance reported it
                **{k: a.get(k) for k in ("water_l", "energy_kwh")},
                **{k: a[k] for k in ("counted_water", "counted_energy", "app_before") if k in a},
            }
        )
        self.finished = self.finished[-MAX_FINISHED:]
        self._book_cycle(self.finished[-1])
        self._count_runtime(self.finished[-1], duration)
        self.events.append(("cycle_finished", self._event_payload(self.finished[-1])))

    # --------------------------------------------------------------- reconcile
    def reconcile(self, items: list[dict[str, Any]], now: datetime | None = None) -> bool:
        """Merge the server-side history (exact start/end, consumption).

        Events are raised only for cycles that ended within the last 6 hours of `now`, so the
        first start does not announce the five old cycles the cloud still remembers."""
        changed = False
        recent = timedelta(hours=6)
        tol = timedelta(minutes=10)
        for it in items:
            start, end = it["start"], it["end"]
            if start is None or end is None:
                continue
            # The cloud keeps entries of a few seconds (with consumption values of a whole wash).
            # They are not cycles and must not be matched with, or merged into, a real one.
            if (end - start).total_seconds() / 60 < MIN_CYCLE_MINUTES:
                continue
            rec = None
            for r in self.finished:
                if r.get("program_id") != it["program_id"] or not r.get("end"):
                    continue
                if abs(r["end"] - end) <= tol or (r.get("start") and abs(r["start"] - start) <= tol):
                    rec = r
                    break
            minutes = round((end - start).total_seconds() / 60, 1)
            if rec is None:
                if minutes < MIN_CYCLE_MINUTES:
                    continue
                self.finished.append(
                    {
                        "program_id": it["program_id"],
                        "program": it["program"],
                        "start": start,
                        "end": end,
                        "duration_min": minutes,
                        "program_min": minutes,
                        "cooling_min": None,
                        "first_remaining_min": None,
                        "extensions": 0,
                        "phases": [],
                        "start_source": "server",
                        "end_source": "server",
                        "end_error_s": None,
                        "water_l": it["water_l"],
                        "energy_kwh": it["energy_kwh"],
                    }
                )
                a = self.active
                if a and a.get("program_id") == it["program_id"] and a.get("started_at") and abs(a["started_at"] - start) <= tol:
                    # the history already has the cycle that is still open here: do not count twice
                    for ckey in ("counted_energy", "counted_water"):
                        if ckey in a:
                            self.finished[-1][ckey] = a[ckey]
                self._book_cycle(self.finished[-1])
                self._count_runtime(self.finished[-1], minutes)
                self._count_consumption(self.finished[-1])
                if now is not None and now - end <= recent:
                    self.events.append(("cycle_data_ready", self._event_payload(self.finished[-1])))
                changed = True
                continue
            # a history entry without a figure does not erase what was counted
            water = it["water_l"] if it["water_l"] is not None else rec.get("water_l")
            energy = it["energy_kwh"] if it["energy_kwh"] is not None else rec.get("energy_kwh")
            if rec.get("end_source") == "server" and rec["start"] == start:
                if (rec["water_l"], rec["energy_kwh"]) != (water, energy):
                    rec["water_l"], rec["energy_kwh"] = water, energy
                    self._count_consumption(rec)
                    changed = True
                continue
            first_server_match = rec.get("end_source") != "server"
            if rec.get("start"):
                rec["start_latency_s"] = round((rec["start"] - start).total_seconds(), 1)
            rec["end_latency_s"] = round((rec["end"] - end).total_seconds(), 1)
            rec.update(
                start=start,
                end=end,
                duration_min=minutes,
                program_min=minutes,
                start_source="server",
                end_source="server",
                water_l=water,
                energy_kwh=energy,
            )
            self._count_runtime(rec, minutes)
            self._count_consumption(rec)
            if first_server_match and now is not None and now - end <= recent:
                self.events.append(("cycle_data_ready", self._event_payload(rec)))
            changed = True
        if changed:
            self.finished.sort(key=lambda r: r["end"] or datetime.min)
            self.finished = self.finished[-MAX_FINISHED:]
        return changed

    # --------------------------------------------------------------- estimates
    def elapsed_min(self, st: DeviceState, now: datetime) -> float | None:
        if st.elapsed_min is not None:  # not provided by the new generation, but trust it if present
            return float(st.elapsed_min)
        a = self.active
        if not a or a["started_at"] is None:
            return None
        end = a.get("zero_since") or now  # the clock stops when the program ends
        return max((end - a["started_at"]).total_seconds() / 60, 0.0)

    def progress(self, st: DeviceState, now: datetime) -> tuple[float | None, float | None]:
        """Return (percent, estimated total minutes)."""
        if st.status_raw == STATUS_END:
            return 100.0, None
        if not self.active:
            return 0.0, None
        a = self.active
        if a.get("zero_since") and a["started_at"]:
            return 100.0, round((a["zero_since"] - a["started_at"]).total_seconds() / 60, 1)
        elapsed = self.elapsed_min(st, now)
        rem = st.remaining_min
        if elapsed is None or rem is None:
            return None, None
        total = elapsed + rem
        if total <= 0:
            return None, None
        return round(min(max(elapsed / total * 100, 0.0), 99.0), 1), round(total, 1)

    def end_estimate(self, now: datetime) -> datetime | None:
        """Anchored at the minute the remaining time last changed, not at the push."""
        a = self.active
        if not a or a["remaining_min"] is None or a.get("zero_since"):
            return None
        est = a["remaining_changed_at"] + timedelta(
            minutes=a["remaining_min"], seconds=self.end_bias_s
        )
        # The device overran its own estimate (e.g. the dryer is still sensing moisture).
        return est if est >= now - timedelta(minutes=1) else None

    def attributes(self, st: DeviceState, now: datetime) -> dict[str, Any]:
        a = self.active
        pct, total = self.progress(st, now)
        out: dict[str, Any] = {
            "estimated_total_minutes": total,
            "typical_minutes": self.typical_minutes(st.program_id),
        }
        if a:
            out.update(
                started_at=a["started_at"].isoformat() if a["started_at"] else None,
                start_source=a["start_source"],
                first_estimate_minutes=a["first_remaining_min"],
                extensions=a["extensions"],
                program_ended_at=a["zero_since"].isoformat() if a.get("zero_since") else None,
                cooling_since=a["cooling_since"].isoformat() if a.get("cooling_since") else None,
            )
        return out


# ------------------------------------------------------------ what the API starts to report
def has_value(value: Any) -> bool:
    """Whether an API field carries information (null, "", [], -32768 and lists/objects of
    such do not; a boolean or a 0 do)."""
    if value is None or value == "" or value == [] or (isinstance(value, int) and value == -32768 and not isinstance(value, bool)):
        return False
    if isinstance(value, dict):
        return any(has_value(v) for k, v in value.items() if k not in ("unit", "key_localized"))
    if isinstance(value, list):
        return any(has_value(v) for v in value)
    return True


def watch_values(raw_state: dict[str, Any] | None) -> dict[str, Any]:
    """The fields of `state` that these appliances do not report today but the API defines."""
    raw_state = raw_state or {}
    remote = raw_state.get("remoteEnable") if isinstance(raw_state.get("remoteEnable"), dict) else {}
    return {
        "state.ecoFeedback": raw_state.get("ecoFeedback"),
        "state.dryingStep": raw_state.get("dryingStep"),
        "state.elapsedTime": raw_state.get("elapsedTime"),
        "state.temperature": raw_state.get("temperature"),
        "state.coreTemperature": raw_state.get("coreTemperature"),
        "state.plateStep": raw_state.get("plateStep"),
        "state.ventilationStep": raw_state.get("ventilationStep"),
        "state.batteryLevel": raw_state.get("batteryLevel"),
        "state.smartGrid": remote.get("smartGrid"),
    }


class ApiWatcher:
    """Notices when a field of the API that was always empty starts to carry data.

    The first observation of a group of fields only records what is already there; after that,
    a field that carries data for the first time is reported once (and never again, even if it
    goes empty later)."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        data = data or {}
        self.appeared: set[str] = set(data.get("appeared") or [])
        self.groups: set[str] = set(data.get("groups") or [])

    def to_dict(self) -> dict[str, Any]:
        return {"appeared": sorted(self.appeared), "groups": sorted(self.groups)}

    def announce(self, key: str) -> bool:
        """True the first time a key is seen (for things reported once, such as an unknown id)."""
        if key in self.appeared:
            return False
        self.appeared.add(key)
        return True

    def observe(self, group: str, values: dict[str, Any]) -> list[tuple[str, Any]]:
        first = group not in self.groups
        self.groups.add(group)
        new: list[tuple[str, Any]] = []
        for path, value in values.items():
            if path in self.appeared or not has_value(value):
                continue
            self.appeared.add(path)
            if not first:
                new.append((path, value))
        return new


def parse_failure(raw: Any) -> dict[str, Any] | None:
    """`failureDetails` is an object (or a list of them): {message, errorNumber}."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if not isinstance(raw, dict):
        return None
    message = raw.get("message")
    number = raw.get("errorNumber")
    if message is None and number is None:
        return None
    return {"message": message, "error_number": number}
