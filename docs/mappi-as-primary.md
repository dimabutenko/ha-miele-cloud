# Can the app API (MAPPI) become the main source? (investigation, 2026-12-07)

Historic: the user chose the full replacement, without the stages below; it is implemented in 0.7.0 (see
`mappi.md`, "The only source"). Companion to `mappi.md`.

**Sources:** the stream recordings of one washer (WQ1000) and one dryer (TQ1000WP), one answer of the appliance list,
the app 4.20.0 (decompiled). Marks: **data** = seen in recordings or answers; **code** = only in the app;
**none** = not found.

## Short answer

Almost every public value has a MAPPI counterpart. Missing: the history of finished cycles, failure details, the
program type and the Smart Grid flag. The general state (off / on / waiting / failure) and the remote control flags
are not in the per-appliance stream the integration reads: they are in the appliance list (`GET /Appliances`, event
stream), which has been read once and never followed.

## Value by value

| Public value or function | MAPPI source | Mark | Notes |
|---|---|---|---|
| Appliance list, serial, model, type, name | list: `ident.serialNo`, `techType`, `applianceType`, `applianceName` | data | serial equals the public fabNumber |
| Module software version (`sw_version`) | none in `ident` | none | `remoteUpdateHostHistory.currentVersion` exists, not compared |
| Status | control 98 `status.id` (1000 preparation, 1001 delayed start, 1002 running, 1003 pause, 1004 completed, 1006 cancelled) | data: 1000, 1002, 1004, 1006; code: the rest | 1004 is **not** public "end of programme", see below |
| Off / on | list: `state.overall` (OFF, ON, PROGRAMMED, WAITING_TO_START, RUNNING, ...) | data: one answer; changes never seen | control 98 disappears when off; that alone cannot tell off from on |
| Program id | `operation.id` of control 98 | data | same ids as public |
| Phase id | `status.currentPhase.id` | data | same ids as public |
| Remaining time | detail 339, seconds | data | public has minutes |
| Start / end time, delayed start | parameters 307 / 136, mode 395 | data (values); code (delayed) | Unix time on the washer, seconds from midnight on the dryer |
| Elapsed, progress | computed by the tracker as today; `overallProgressPercent` also exists | data | |
| Door | control 1, `currentPhase.attributes[107]`: ...881 open, ...882 closed, ...885 locked (883/884 locking, unlocking) | data + code | matches the door opening times of both appliances |
| Failure flag | `state.overall = FAILURE`; control 1 status 8 `DEVICE_ERROR` | code | no failure has ever been seen |
| Failure details (text, number) | none (`/V2/.../Failures` answers 404 for these appliances) | none | a notification may carry a text; not seen |
| Info signal | `controls[].notifications` | data (dryer 19900) | already implemented |
| Remote control | list: `remoteOperationStatus.isRemoteControlActivated`; setting 267 | data: one answer | may differ from public `fullRemoteControl` (that one was off with the door open) |
| Mobile start | user request 20 listed on control 98; list: `isRemoteStartActivated` | data | |
| Smart Grid | none as a state flag | none | there is a SmartStart setting; equivalence not checked |
| Target temperature, spin speed | parameters 323, 294 | data | |
| Measured temperature | none in either API | - | |
| Drying step | detail 660 (reached), parameter 118 (target) | data, meaning inferred | |
| Program type | none (operation `groups` is something else) | none | |
| Energy / water so far | details 126 / 127 | data | already implemented |
| Forecasts | details 128 / 129 (percent) | data | not compared with public |
| TwinDos levels | settings 480 / 481 | data | already implemented |
| Start / stop / pause | `PATCH` control 98, requests 20 / 23 or 21 / 22 | data: start, abort on the dryer; code: pause | washer never written |
| Power off / on | `PATCH` control 1 request 2 / control 5 request 1 (the app's own actions) | code; requests listed in data | control 5 is `COM_BASE`, today dropped by `sanitize` |
| Pushed actions | `supportedUserRequests` | data | |
| `lastUsedPrograms` (exact start, end, consumption per cycle) | none | none | the app has a model for latest runs, but 4.20.0 requests `ManagedFeatures` there; `/V2/.../LatestProgramRuns` rejects these appliances |
| Cycle records, `cycle_finished` | own tracker, as today | - | needs only the state above |
| Consumption of a cycle, `cycle_data_ready` | statistics 3 / 4, written when the door is opened | data | already used for the top-up |
| Cycles missed while HA was down | lifetime statistics 1, 2, 19 | data | totals can be repaired, cycle records cannot; runtime only in whole hours |
| Event `miele_cloud_unknown_id` | same ids | data | |
| Event `miele_cloud_new_data` | watches public fields only | - | would need a MAPPI version or be dropped |

### The "completed" trap

The dryer reports `status.id` 1004 from the start of comfort cooling (17:23 in the second recording); the "program
finished" automation fired at 17:44:37, when anti-crease started (phase 11029 at 17:44:35). So public status was
still "in use" in between. Mapping 1004 to public status 7 would announce the end 21 minutes early. 1004 with a
cooling phase has to stay "in use" and let the tracker decide, as it does now. When public turns to 7 relative to
the MAPPI codes has to be recorded from both APIs side by side.

## What could break

| Consumer | Depends on | Risk |
|---|---|---|
| Entity ids, history, long-term statistics, stored totals | unique id `<serial>_<key>`, `miele_cloud:<serial>_*` | none if the serial and keys stay; entities without a source stay behind as unavailable |
| `washer_finished`, `dryer_finished` | `binary_sensor.*_program_finished` (tracker) | wrong time if the status mapping is wrong |
| `miele_unknown_program_or_phase_id` | event | none |
| `miele_api_new_data` | event of public fields | goes silent without the public API |
| Grafana laundry dashboard | `status_raw` (public codes), `phase_id`, `program_id`, `current_energy`, `current_water`, `running`, `running_time_total` | none only if `status_raw` keeps the public codes |
| Card | status keys, `program_key`, `phase_key`, `running`, `finished`, `anti_crease`, `door` | keys are made from public English names: they need a fixed id to key table (`is_cooling` and `is_anti_crease` also read the English phase name) |

(Dashboard checked against the repository copy of 2026-11-30, not the live one.)

## Options

| | Full replacement | MAPPI primary, public optional | Keep as is |
|---|---|---|---|
| Developer credentials needed | no | only for the fallback | yes |
| Lost | cycle history, failure details, program type, Smart Grid | nothing while the fallback is configured | nothing |
| Risk | one undocumented API, everything stops with it | two code paths to maintain | none new |
| Gain | one login | one login possible, seconds instead of minutes | - |

**Recommendation:** MAPPI primary with an optional public fallback, reached through a comparison phase; no full
replacement now. For an installation that already has both logins the visible gain is small, so each step must be
worth it on its own.

## Stages

1. Live check, `GET` only (needs approval): follow the appliance list together with the two appliance streams during
   a dryer and a washer cycle. Questions: do the streams coexist on one login (the app does it), does `state` come as
   updates, what do the remote flags do.
2. Comparison mode: build the same `DeviceState` from MAPPI beside the public one, change no entity, keep the
   disagreements in the diagnostics. A few real cycles, including pause, delayed start and abort.
3. Switch value by value (the agreed "Data sources" step), public as the fallback; `status_raw` and the keys stay.
4. Public API optional: setup with the app login only, migration of the config entry, `cycle_data_ready` from the
   statistics. Existing installations keep their entry.

Not verifiable on demand: failures. Also not verified: token refresh over days, countries other than PL.
