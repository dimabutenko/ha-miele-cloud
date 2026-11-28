"""Plain-assert tests for model.py (run: python -I tests/test_model.py)."""

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "custom_components" / "miele_cloud" / "model.py"
spec = importlib.util.spec_from_file_location("miele_model", path)
model = importlib.util.module_from_spec(spec)
sys.modules["miele_model"] = model  # dataclasses needs the module registered
spec.loader.exec_module(model)

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def mins(n):
    return T0 + timedelta(minutes=n)


def raw_state(status=5, rem=(0, 10), prog=10022, phase=11018, **extra):
    return {
        "ProgramID": {"value_raw": prog, "value_localized": "Delicates" if prog else None},
        "status": {"value_raw": status},
        "programPhase": {"value_raw": phase, "value_localized": "Drying" if phase else None},
        "remainingTime": list(rem),
        "startTime": [0, 0],
        "elapsedTime": [],
        "signalDoor": False,
        "signalFailure": False,
        "signalInfo": False,
        "remoteEnable": {"fullRemoteControl": True, "smartGrid": None, "mobileStart": True},
        "spinningSpeed": {"unit": "rpm", "value_raw": None, "value_localized": None},
        "dryingStep": {"value_raw": None, "value_localized": ""},
        "ecoFeedback": None,
        **extra,
    }


def st(status=5, rem=(0, 10), **kw):
    return model.parse_state(raw_state(status, rem, **kw))


def test_parse():
    s = st()
    assert s.status_key == "in_use" and s.program == "Delicates" and s.program_id == 10022
    assert s.phase == "Drying" and s.remaining_min == 10 and s.start_in_min is None
    assert s.elapsed_min is None and s.mobile_start is True and s.drying_step is None
    off = st(1, (0, 0), prog=0, phase=0)
    assert off.status_key == "off" and off.program is None and off.program_id is None
    assert off.phase is None and off.remaining_min == 0
    assert model.parse_state(None).status_key is None
    assert model.hm_to_minutes([2, 14]) == 134 and model.hm_to_minutes([]) is None
    assert model.learn_names(raw_state()) == ((10022, "Delicates"), (11018, "Drying"))


def test_fresh_cycle_progress_and_end():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-5))
    tr.touch(T0)  # pings keep arriving while the machine is idle
    tr.update(st(5, (1, 0)), T0)
    assert tr.active["start_source"] == "transition" and tr.active["started_at"] == T0
    assert tr.progress(st(5, (1, 0)), T0) == (0.0, 60.0)
    s = st(5, (0, 30))
    tr.update(s, mins(30))
    assert tr.progress(s, mins(30)) == (50.0, 60.0)
    # end is anchored to the tick, not to the (later) moment of the query
    assert tr.end_estimate(mins(30) + timedelta(seconds=40)) == mins(60)
    tr.touch(mins(30) + timedelta(seconds=40))
    last = st(5, (0, 0))
    tr.update(last, mins(60))
    assert tr.progress(last, mins(60))[0] == 100.0  # 0:00 after counting down = program over
    done = st(7, (0, 0), phase=0)
    tr.update(done, mins(61))
    assert tr.progress(done, mins(61))[0] == 100.0
    assert not tr.is_active and len(tr.finished) == 1
    rec = tr.finished[0]
    assert rec["duration_min"] == 60.0 and rec["start_source"] == "transition"
    assert rec["end_source"] == "zero" and rec["released_at"] == mins(61)
    assert rec["end_error_s"] == 0.0  # last positive tick: rem 0:30 at +30 -> predicted +60, ended +60


def test_dryer_adds_time():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (0, 40)), T0)
    tr.update(st(5, (0, 2)), mins(38))
    s = st(5, (0, 25))  # moisture check: +23 min
    tr.update(s, mins(40))
    assert tr.active["extensions"] == 1 and tr.active["adjustments"][0]["to"] == 25
    pct, total = tr.progress(s, mins(40))
    assert total == 65.0 and pct == 61.5  # honest recalculation, not a frozen 99 %
    assert [p["phase"] for p in tr.active["phases"]] == [11018]


def test_real_dryer_sequence_ends_at_zero_not_at_release():
    """Replay of the logged dryer cycle: 0:00 + new phase, then ~43 min of crease guard."""
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (0, 3)), T0)
    tr.update(st(5, (0, 1)), mins(2))
    assert tr.is_running(st(5, (0, 1))) is True and tr.is_finished(st(5, (0, 1))) is False
    s0 = st(5, (0, 0), phase=11055)
    tr.update(s0, mins(3.5))
    assert tr.active["zero_since"] == mins(3.5) and tr.end_estimate(mins(4)) is None
    assert tr.is_running(s0) is False and tr.is_finished(s0) is True  # in use, but the program is over
    assert tr.elapsed_min(s0, mins(30)) == 3.5  # the clock stopped at the end of the program
    assert tr.progress(s0, mins(30)) == (100.0, 3.5)  # still "in use", but the program is done
    tr.update(st(5, (0, 0), phase=11029), mins(32))
    tr.touch(mins(47))
    tr.update(st(3, (1, 11), phase=0), mins(47))  # the user picks a new program
    rec = tr.finished[0]
    assert rec["end"] == mins(3.5) and rec["end_source"] == "zero"
    assert rec["released_at"] == mins(47) and rec["duration_min"] == 3.5
    assert [p["phase"] for p in tr.finished[0]["phases"]] == [11018, 11055, 11029]
    assert model.snake("Main wash") == "main_wash" and model.snake("Darks/Denim") == "darks_denim"
    assert model.snake(None) is None and model.snake("   ") is None
    assert tr.planned_start is None  # status 3 with startTime 0:00: just a selected program


def test_extension_after_zero_reopens_the_program():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (0, 5)), T0)
    tr.update(st(5, (0, 0)), mins(5))
    assert tr.active["zero_since"] == mins(5)
    tr.update(st(5, (0, 12)), mins(6))  # moisture sensor: not dry yet
    assert tr.active["zero_since"] is None and tr.active["extensions"] == 1


def test_overrun_has_no_end_time():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (0, 1)), T0)
    assert tr.end_estimate(mins(1)) is not None
    assert tr.end_estimate(mins(10)) is None  # stuck on 0:01 for ages: unknown, not wrong


def test_restart_mid_cycle_keeps_start():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (1, 0)), T0)
    saved = json.loads(json.dumps(tr.to_dict()))  # what the Store would hold
    tr2 = model.CycleTracker(saved)
    s = st(5, (0, 40))
    tr2.update(s, mins(20) + timedelta(seconds=30))  # HA was away for 20 min
    assert tr2.active["started_at"] == T0 and tr2.active["start_source"] == "transition"
    assert tr2.progress(s, mins(20))[0] == 33.3


def test_cycle_finished_while_away_uses_prediction():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (0, 30)), T0)
    tr.update(st(5, (0, 20)), mins(10))
    tr2 = model.CycleTracker(json.loads(json.dumps(tr.to_dict())))
    tr2.update(st(1, (0, 0), prog=0, phase=0), mins(200))  # back much later, idle
    rec = tr2.finished[0]
    assert rec["end_source"] == "late" and rec["end"] == mins(30)  # last tick 20 min + 10...


def test_first_sight_uses_typical_duration():
    tr = model.CycleTracker()
    tr.finished.append({"program_id": 10022, "duration_min": 60.0, "end": mins(-300)})
    s = st(5, (0, 20))
    tr.update(s, T0)  # nothing known: HA just started while the dryer runs
    assert tr.active["start_source"] == "estimated"
    assert tr.progress(s, T0) == (66.7, 60.0)
    tr2 = model.CycleTracker()
    tr2.update(s, T0)
    assert tr2.active["start_source"] == "unknown" and tr2.progress(s, T0) == (None, None)


def test_idle_for_hours_then_start_is_not_late():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), T0)
    for h in range(1, 7):
        tr.touch(T0 + timedelta(hours=h))  # SSE pings only
    s = st(5, (1, 30))
    tr.update(s, T0 + timedelta(hours=6, seconds=5))
    assert tr.active["start_source"] == "transition"


def test_start_during_downtime_is_marked_late():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), T0)  # HA stops here, comes back 2 h later
    tr2 = model.CycleTracker(json.loads(json.dumps(tr.to_dict())))
    tr2.update(st(5, (0, 30)), T0 + timedelta(hours=2))
    assert tr2.active["start_source"] == "late"


def test_short_blip_is_not_a_cycle():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (0, 10)), T0)
    tr.update(st(1, (0, 0), prog=0, phase=0), T0 + timedelta(seconds=40))
    assert tr.finished == []


def test_reconcile_with_server_history():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st(5, (1, 0), prog=10047), T0 + timedelta(seconds=8))
    tr.touch(mins(61))  # pings kept arriving during the cycle
    tr.update(st(7, (0, 0), prog=10047, phase=0), mins(61))
    raw = [
        {"ProgramID": {"value_raw": 10047, "value_localized": "Bed Linens"},
         "startAt": T0.isoformat().replace("+00:00", "Z"),
         "endAt": mins(60).isoformat().replace("+00:00", "Z"),
         "waterConsumption": {"value": 41.83, "unit": "l"},
         "energyConsumption": {"value": 0.45, "unit": "kWh"}, "energyMonitoring": None},
        {"ProgramID": {"value_raw": 10047, "value_localized": "Bed Linens"},
         "startAt": "2026-11-22T11:00:46Z", "endAt": "2026-11-22T11:01:00Z",
         "waterConsumption": None, "energyConsumption": None},  # aborted blip: ignored
        {"ProgramID": {"value_raw": 10029, "value_localized": "Express 20"},
         "startAt": "2026-11-20T12:20:33Z", "endAt": "2026-11-20T12:52:26Z",
         "waterConsumption": {"value": 6.89}, "energyConsumption": {"value": 0.1}},
    ]
    items = model.parse_last_used(raw)
    assert tr.reconcile(items) is True
    assert len(tr.finished) == 2  # ours (corrected) + the one we were not around for
    ours = [r for r in tr.finished if r["program_id"] == 10047][0]
    assert ours["start"] == T0 and ours["end"] == mins(60) and ours["duration_min"] == 60.0
    assert ours["start_source"] == "server" and ours["water_l"] == 41.83 and ours["energy_kwh"] == 0.45
    assert ours["start_latency_s"] == 8.0 and ours["end_latency_s"] == 60.0
    assert tr.typical_minutes(10047) == 60.0 and tr.typical_minutes(10029) == 31.9
    assert tr.reconcile(items) is False  # idempotent
    assert model.CycleTracker(json.loads(json.dumps(tr.to_dict()))).finished[0]["end"] is not None


def test_end_bias_calibration():
    tr = model.CycleTracker()
    for i in range(3):  # three cycles that really ended 30 s after the prediction
        tr.finished.append({"program_id": 1, "end_error_s": 30.0})
    assert tr.end_bias_s == 30.0
    tr.finished.append({"program_id": 1, "end_error_s": 5000.0})
    tr.finished.append({"program_id": 1, "end_error_s": 5000.0})
    tr.finished.append({"program_id": 1, "end_error_s": 5000.0})
    assert tr.end_bias_s == 0.0  # implausible bias is ignored


def test_elapsed_time_from_device_wins():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    s = model.parse_state(raw_state(5, (0, 30), elapsedTime=[0, 30]))
    tr.update(s, T0)
    assert tr.progress(s, T0) == (50.0, 60.0)


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
        print("ok", name)
