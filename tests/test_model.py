"""Plain-assert tests for model.py (run: python -I tests/test_model.py)."""

import dataclasses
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


def st(status=5, rem=(0, 10), prog=10022, phase=11018, **extra):
    return model.DeviceState(
        status_raw=status,
        program_id=prog or None,
        program="Delicates" if prog else None,
        program_key="delicates" if prog else None,
        phase_raw=phase or None,
        phase="Drying" if phase else None,
        remaining_min=rem[0] * 60 + rem[1],
        **extra,
    )


def test_state():
    assert st().status_key == "in_use" and model.DeviceState().status_key is None
    assert model.snake("Main wash") == "main_wash" and model.snake("Darks/Denim") == "darks_denim"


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
    assert rec["end_source"] == "finished" and rec["released_at"] == mins(61)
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
    s0 = st(5, (0, 0), phase=11029)
    tr.update(s0, mins(3.5))
    assert tr.active["zero_since"] == mins(3.5) and tr.end_estimate(mins(4)) is None
    assert tr.is_running(s0) is False and tr.is_finished(s0) is True  # in use, but the program is over
    assert tr.elapsed_min(mins(30)) == 3.5  # the clock stopped at the end of the program
    assert tr.progress(s0, mins(30)) == (100.0, 3.5)  # still "in use", but the program is done
    tr.update(st(5, (0, 0), phase=11029), mins(32))
    tr.touch(mins(47))
    tr.update(st(3, (1, 11), phase=0), mins(47))  # the user picks a new program
    rec = tr.finished[0]
    assert rec["end"] == mins(3.5) and rec["end_source"] == "finished"
    assert rec["released_at"] == mins(47) and rec["duration_min"] == 3.5
    assert [p["phase"] for p in tr.finished[0]["phases"]] == [11018, 11029]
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


def test_end_bias_calibration():
    tr = model.CycleTracker()
    for i in range(3):  # three cycles that really ended 30 s after the prediction
        tr.finished.append({"program_id": 1, "end_error_s": 30.0})
    assert tr.end_bias_s == 30.0
    tr.finished.append({"program_id": 1, "end_error_s": 5000.0})
    tr.finished.append({"program_id": 1, "end_error_s": 5000.0})
    tr.finished.append({"program_id": 1, "end_error_s": 5000.0})
    assert tr.end_bias_s == 0.0  # implausible bias is ignored


def _run_cycle(tr, start_min, minutes, prog=10047):
    tr.touch(mins(start_min))
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(start_min - 1))
    tr.touch(mins(start_min))
    tr.update(st(5, (1, 0), prog=prog), mins(start_min))
    tr.touch(mins(start_min + minutes))
    tr.update(st(7, (0, 0), prog=prog, phase=0), mins(start_min + minutes))


def test_totals_count_cycles_and_runtime():
    tr = model.CycleTracker()
    assert tr.totals == {"cycles": 0, "runtime_min": 0.0, "energy_kwh": None, "water_l": None}
    _run_cycle(tr, 0, 60)
    _run_cycle(tr, 100, 30)
    assert tr.totals["cycles"] == 2 and tr.totals["runtime_min"] == 90.0
    assert tr.totals["energy_kwh"] is None and tr.totals["water_l"] is None  # dryer-like: no data, stays unknown
    saved = json.loads(json.dumps(tr.to_dict()))
    assert model.CycleTracker(saved).totals == tr.totals  # survives a restart


def test_totals_backfilled_from_old_storage():
    old = {"finished": [
        {"program_id": 1, "program": "A", "duration_min": 60.0, "end": mins(60).isoformat(), "water_l": 40.0, "energy_kwh": 0.4},
        {"program_id": 2, "program": "B", "duration_min": 30.0, "end": mins(100).isoformat(), "water_l": None, "energy_kwh": None},
    ]}
    tr = model.CycleTracker(old)
    assert tr.totals == {"cycles": 2, "runtime_min": 90.0, "energy_kwh": 0.4, "water_l": 40.0}


def _consumed(tr, start_min, minutes, water, energy, prog=10047):
    """A cycle whose consumption was reported while it ran."""
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(start_min - 1))
    tr.update(st(5, (3, 0), prog=prog), mins(start_min))
    tr.count_running({"water_l": water, "energy_kwh": energy}, mins(start_min + 10))
    tr.update(st(7, (0, 0), prog=prog, phase=0), mins(start_min + minutes))


def test_ledger_books_consumption_when_counted_and_runtime_at_the_end():
    tr = model.CycleTracker()
    _consumed(tr, 0, 90, 40.0, 0.5)  # 12:00 -> 13:30
    assert tr.ledger["water_l"] == {T0.isoformat(): 40.0} and tr.ledger["energy_kwh"] == {T0.isoformat(): 0.5}
    assert tr.ledger["cycles"] == {T0.replace(hour=13).isoformat(): 1.0}
    assert tr.ledger["runtime_min"] == {T0.replace(hour=13).isoformat(): 90.0}
    saved = json.loads(json.dumps(tr.to_dict()))
    assert model.CycleTracker(saved).ledger == tr.ledger  # survives a restart


def test_counted_for_the_typed_reading():
    tr = model.CycleTracker()
    assert tr.counted("energy_kwh") == 0.0 and tr.counted("runtime_h") == 0.0
    _consumed(tr, 0, 90, 40.0, 0.5)
    assert tr.counted("water_l") == 40.0 and tr.counted("runtime_h") == 1.5


def test_events_for_a_finished_cycle_and_its_data():
    tr, start = _running_cycle()
    before = {"energy_kwh": [7.5, 0.511]}
    tr.count_running({"energy_kwh": 0.3}, start + timedelta(minutes=10))
    tr.count_statistics(before, start + timedelta(minutes=10))
    end = start + timedelta(minutes=90)
    tr.update(st(7, (0, 0), phase=0), end)
    (kind, payload), = tr.pop_events()
    assert kind == "cycle_finished" and payload["program_key"] == "delicates"
    tr.count_statistics({"energy_kwh": [7.85, 0.35]}, end)
    (kind, payload), = tr.pop_events()
    assert kind == "cycle_data_ready" and payload["energy_kwh"] == 0.35
    json.dumps(payload)  # event attributes must be JSON-serialisable
    tr.count_statistics({"energy_kwh": [9.0, 0.9]}, end)
    assert tr.pop_events() == []  # announced once


def test_data_stored_by_the_version_with_the_public_api_is_kept():
    old = {"totals_version": 2, "last_status": 1, "totals": {"cycles": 4, "runtime_min": 378.0, "energy_kwh": 1.11, "water_l": 97.45},
           "ledger": {"cycles": {T0.isoformat(): 4.0}},
           "finished": [{"program_id": 10047, "program": "x", "program_key": "bed_linens", "start": T0.isoformat(),
                         "end": mins(60).isoformat(), "duration_min": 60.0, "start_source": "server",
                         "end_source": "server", "water_l": 40.0, "energy_kwh": 0.4}]}
    tr = model.CycleTracker(old)
    assert tr.totals == old["totals"] and tr.ledger == old["ledger"] and tr.finished[0]["end"] == mins(60)
    assert model.Announced({"appeared": ["unknown.phase.1"], "groups": ["state"]}).announce("unknown.phase.1") is False


def test_program_stats_and_averages():
    tr = model.CycleTracker()
    for i, (prog, name, minutes, water, energy) in enumerate([
        (1, "Cottons", 60, 40.0, 0.4), (1, "Cottons", 80, 50.0, 0.6), (2, "Express 20", 30, 7.0, 0.1)]):
        _run_cycle(tr, i * 200, minutes, prog=prog)
        tr.finished[-1].update(program=name, water_l=water, energy_kwh=energy)
    stats = tr.program_stats()
    assert list(stats)[0] == "Cottons" and stats["Cottons"]["cycles"] == 2
    assert stats["Cottons"]["avg_minutes"] == 70.0 and stats["Cottons"]["avg_water_l"] == 45.0
    assert stats["Express 20"]["avg_energy_kwh"] == 0.1
    avg = tr.averages()
    assert avg["avg_minutes"] == 56.7 and avg["avg_energy_kwh"] == 0.37


def test_ledger_is_not_capped_with_the_history():
    tr = model.CycleTracker()
    for i in range(70):  # more cycles than the 60 kept in the history
        _run_cycle(tr, i * 300, 60)
    assert len(tr.finished) == 60
    assert tr.totals["cycles"] == 70 and sum(tr.ledger["cycles"].values()) == 70


def test_ledger_backfilled_from_old_storage():
    old = {"finished": [
        {"program_id": 1, "program": "A", "duration_min": 60.0, "end": mins(60).isoformat(), "water_l": 40.0, "energy_kwh": 0.4},
    ]}
    tr = model.CycleTracker(old)
    hour = mins(60).replace(minute=0).isoformat()
    assert tr.ledger == {"cycles": {hour: 1.0}, "runtime_min": {hour: 60.0}, "energy_kwh": {hour: 0.4}, "water_l": {hour: 40.0}}
    assert tr.ledger_dirty is True  # imported into Home Assistant after every start


def test_old_storage_with_a_merged_blip_is_rebuilt():
    bad = {"finished": [
        {"program_id": 10047, "program": "Bed Linens", "start": mins(0.5).isoformat(), "end": mins(0.75).isoformat(),
         "duration_min": 0.2, "water_l": 50.88, "energy_kwh": 0.55, "end_source": "server", "start_source": "server"},
        {"program_id": 10029, "program": "Express 20", "start": mins(300).isoformat(), "end": mins(330).isoformat(),
         "duration_min": 30.0, "water_l": 6.89, "energy_kwh": 0.1, "end_source": "server", "start_source": "server"},
    ], "totals": {"cycles": 2, "runtime_min": 30.2, "energy_kwh": 0.65, "water_l": 57.77}, "ledger": {"cycles": {"x": 2.0}}}
    tr = model.CycleTracker(bad)
    assert len(tr.finished) == 1 and tr.totals == {"cycles": 1, "runtime_min": 30.0, "energy_kwh": 0.1, "water_l": 6.89}
    assert sum(tr.ledger["water_l"].values()) == 6.89 and "x" not in tr.ledger["cycles"]
    again = model.CycleTracker(json.loads(json.dumps(tr.to_dict())))
    assert again.totals == tr.totals  # a current-version storage is taken as it is


def st_phase(status, rem, name, raw=11055, prog=10050):
    return dataclasses.replace(st(status, rem, prog=prog, phase=raw), phase=name)


def test_dryer_cooling_is_a_phase_of_the_cycle_and_not_the_end():
    """Real data 2026-11-29: remaining 0:00 and "Comfort cooling" 18:13, the door stays locked."""
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st_phase(5, (0, 30), "Drying", 11018), T0)
    tr.update(st_phase(5, (0, 1), "Drying", 11018), mins(29))
    cool = st_phase(5, (0, 0), "Comfort cooling • Finish", 11055)
    tr.update(cool, mins(30))
    assert tr.active["zero_since"] == mins(30) and tr.active["cooling_since"] == mins(30)
    assert tr.is_finished(cool) is False and tr.is_running(cool) is True  # still working, door locked
    assert tr.progress(cool, mins(40))[0] == 100.0 and tr.end_estimate(mins(40)) is None
    tr.update(cool, mins(50))
    assert tr.is_finished(cool) is False
    done = st_phase(5, (0, 0), "Finish • Anti-crease", 11029)
    tr.update(done, mins(58.5))
    assert tr.active["finished_at"] == mins(58.5)
    assert tr.is_finished(done) is True and tr.is_running(done) is False
    # released later: the end of the cycle is the real end, the program time stays separate
    tr.touch(mins(80))
    tr.update(st(3, (1, 11), phase=0), mins(80))
    rec = tr.finished[0]
    assert rec["end"] == mins(58.5) and rec["end_source"] == "finished" and rec["released_at"] == mins(80)
    assert rec["duration_min"] == 58.5 and rec["program_min"] == 30.0 and rec["cooling_min"] == 28.5
    assert [p["name"] for p in rec["phases"]] == ["Drying", "Comfort cooling • Finish", "Finish • Anti-crease"]
    assert tr.typical_minutes(10050) == 30.0  # the program time, not the cooling
    payload = tr._event_payload(rec)
    assert payload["program_minutes"] == 30.0 and payload["cooling_minutes"] == 28.5 and payload["duration_minutes"] == 58.5
    assert payload["program_ended_at"] == mins(30).isoformat()


def test_washer_is_finished_at_zero_or_at_the_end_status():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st_phase(5, (0, 20), "Spin", 11010, prog=10047), T0)
    zero = st_phase(5, (0, 0), "Spin", 11010, prog=10047)
    tr.update(zero, mins(20))
    assert tr.is_finished(zero) is True  # no cooling: zero is the end
    end = st_phase(7, (0, 0), "Finish • Anti-crease", 11029, prog=10047)
    tr.touch(mins(21))
    tr.update(end, mins(21))
    assert tr.finished[0]["end"] == mins(20) and tr.finished[0]["duration_min"] == 20.0


def test_cooling_extended_again_is_not_finished():
    tr = model.CycleTracker()
    tr.update(st(1, (0, 0), prog=0, phase=0), mins(-1))
    tr.update(st_phase(5, (0, 5), "Drying", 11018), T0)
    tr.update(st_phase(5, (0, 0), "Drying", 11018), mins(5))
    assert tr.active["finished_at"] == mins(5)
    tr.update(st_phase(5, (0, 12), "Drying", 11018), mins(6))  # moisture: not dry yet
    assert tr.active["finished_at"] is None and tr.active["zero_since"] is None


def test_anti_crease_is_a_phase():
    assert model.is_anti_crease(st_phase(5, (0, 0), "Finish • Anti-crease", 11029)) is True
    assert model.is_anti_crease(st_phase(5, (0, 0), "Comfort cooling • Finish", 11055)) is False
    assert model.is_anti_crease(st_phase(5, (0, 10), "Drying", 11018)) is False
    assert model.is_anti_crease(st(1, (0, 0), prog=0, phase=0)) is False


def test_announce_once():
    w = model.Announced()
    assert w.announce("unknown.phase.1") is True
    assert w.announce("unknown.phase.1") is False
    assert model.Announced(w.to_dict()).announce("unknown.phase.1") is False


def test_phase_in_cycle():
    assert model.phase_in_cycle(5) and model.phase_in_cycle(6) and model.phase_in_cycle(7)
    assert not model.phase_in_cycle(3) and not model.phase_in_cycle(1) and not model.phase_in_cycle(None)


def _running_cycle(prog=10047):
    tr = model.CycleTracker()
    start = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    tr.update(st(1, (0, 0), prog=0, phase=0), start - timedelta(minutes=1))
    tr.update(st(5, (1, 30), prog=prog), start)
    return tr, start


def test_running_consumption_is_counted_and_topped_up():
    tr, start = _running_cycle()
    before = {"energy_kwh": [7.5, 0.511]}
    # the first minutes may still show the figure of the previous cycle
    assert not tr.count_running({"energy_kwh": 0.511}, start + timedelta(minutes=1))
    assert not tr.count_statistics(before, start + timedelta(minutes=1))
    assert tr.totals["energy_kwh"] is None
    tr.count_running({"energy_kwh": 0.2, "water_l": None}, start + timedelta(minutes=10))
    tr.count_statistics(before, start + timedelta(minutes=10))
    tr.count_running({"energy_kwh": 0.463}, start + timedelta(minutes=90))
    tr.count_running({"energy_kwh": 0.1}, start + timedelta(minutes=91))  # never goes down
    assert tr.totals["energy_kwh"] == 0.463 and tr.totals["water_l"] is None
    tr = model.CycleTracker(json.loads(json.dumps(tr.to_dict())))  # survives a restart
    end = start + timedelta(minutes=120)
    tr.update(st(1, (0, 0), prog=0, phase=0), end)
    assert tr.finished[-1]["energy_kwh"] == 0.463 and tr.totals["energy_kwh"] == 0.463
    assert not tr.count_statistics(before, end)  # not updated yet: keep the running value
    assert tr.count_statistics({"energy_kwh": [8.013, 0.511]}, end)
    assert tr.totals["energy_kwh"] == 0.511 and tr.finished[-1]["energy_kwh"] == 0.511
    assert not tr.count_statistics({"energy_kwh": [9.0, 0.9]}, end)  # only once
    assert round(sum(tr.ledger["energy_kwh"].values()), 3) == 0.511


for name, fn in list(globals().items()):
    if name.startswith("test_"):
        fn()
        print("ok", name)
