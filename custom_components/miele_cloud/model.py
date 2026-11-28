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

    @property
    def status_key(self) -> str | None:
        return STATUS_KEYS.get(self.status_raw) if self.status_raw is not None else None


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
    "zero_since", "released_at",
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

    def to_dict(self) -> dict[str, Any]:
        return _to_json(
            {
                "active": self.active,
                "finished": self.finished[-MAX_FINISHED:],
                "last_status": self.last_status,
                "last_seen": self.last_seen,
                "planned_start": self.planned_start,
            }
        )

    # ------------------------------------------------------------------ stats
    def typical_minutes(self, program_id: int | None) -> float | None:
        if program_id is None:
            return None
        durations = [
            r["duration_min"]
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
        return self.program_ended or st.status_raw == STATUS_END

    def is_running(self, st: DeviceState) -> bool:
        return st.status_raw == 5 and not self.program_ended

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
        if zero is not None and zero <= now and end_source == "transition":
            now, end_source = zero, "zero"  # program end, not the later status change
        started = a["started_at"]
        duration = round((now - started).total_seconds() / 60, 1) if started else None
        if duration is not None and duration < MIN_CYCLE_MINUTES:
            return
        error = None
        lp = a.get("last_positive")
        if lp and lp.get("rem") and end_source in ("transition", "zero"):
            predicted = lp["at"] + timedelta(minutes=lp["rem"])
            error = round((now - predicted).total_seconds(), 1)
        self.finished.append(
            {
                "program_id": a["program_id"],
                "program": a["program"],
                "start": started,
                "end": now,
                "duration_min": duration,
                "first_remaining_min": a["first_remaining_min"],
                "extensions": a["extensions"],
                "phases": a["phases"],
                "start_source": a["start_source"],
                "end_source": end_source,
                "released_at": released,
                "end_error_s": error,
                "water_l": None,
                "energy_kwh": None,
            }
        )
        self.finished = self.finished[-MAX_FINISHED:]

    # --------------------------------------------------------------- reconcile
    def reconcile(self, items: list[dict[str, Any]]) -> bool:
        """Merge the server-side history (exact start/end, consumption)."""
        changed = False
        tol = timedelta(minutes=10)
        for it in items:
            start, end = it["start"], it["end"]
            if start is None or end is None:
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
                changed = True
                continue
            if rec.get("end_source") == "server" and rec["start"] == start:
                if (rec["water_l"], rec["energy_kwh"]) != (it["water_l"], it["energy_kwh"]):
                    rec["water_l"], rec["energy_kwh"] = it["water_l"], it["energy_kwh"]
                    changed = True
                continue
            if rec.get("start"):
                rec["start_latency_s"] = round((rec["start"] - start).total_seconds(), 1)
            rec["end_latency_s"] = round((rec["end"] - end).total_seconds(), 1)
            rec.update(
                start=start,
                end=end,
                duration_min=minutes,
                start_source="server",
                end_source="server",
                water_l=it["water_l"],
                energy_kwh=it["energy_kwh"],
            )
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
            )
        return out
