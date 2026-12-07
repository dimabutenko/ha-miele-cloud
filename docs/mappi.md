# The Miele app API (MAPPI): notes

**Since 0.7.0 it is the only source** (user decision, 2026-12-07); the 3rd party API was removed. The last state
with both is tag `last-public-api`. Sections below that speak of a second or optional source, or of a source
selection, record the way there; "The only source" overrides them.

**Goal (user, 2026-12-07):** a full integration that can replace the Miele app, for the washer and the dryer
alike; expose as much as can be read. The field table, the design and the stages are agreed, implementation may
start. Writing through MAPPI (`PATCH`): examining it is agreed; ask before the first request is sent to Miele.

Design notes only; task status lives in `HANDOFF.md`. Never put tokens, serials, UUIDs, network data or
addresses into this file.

## The two APIs

- **Public** (`api.mcs3.miele.com/v1`): the official 3rd party API the integration uses today.
- **MAPPI** (`rest-eu.domestic.miele-iot.com/Appliances`): the API of the Miele app. Undocumented, may change
  without notice. It does not accept the public API's token (HTTP 403, checked 2026-12-07), so it needs a
  second login. Appliances are matched by serial number (identical in both APIs, checked on a washer and a dryer).

## Login

Optional step in the options flow: a link to the app login (`client_id=com.miele.app.consumer`, scope
`openid mcs bpdata`, redirect `miele://oauth2-code/`, no PKCE) and a field for the pasted redirect URL. Login
code can follow miele_lan `cloud.py` (MIT, attribute). Tokens are stored apart from the public API tokens. A
MAPPI auth failure must not start a re-authentication of the whole integration (a repair issue asks to log in
again). Login endpoints and the REST host come from `/V3/Locales?org=<country>`; only Miele domains are accepted.
Verified for PL only: countries whose login is on `prod.map.miele-iot.com` may need another `client_id` (miele_lan
has a per-country table).

## Transport

- `GET /Appliances/{id}?verbose=...` with `Accept: text/event-stream`, one stream per appliance.
- Events: `FULL` (whole tree), `UPDATE` (list of `replace` operations with a JSONPath such as
  `$.controls.data[?(@.id==98)].status.overallProgressPercent`), `EMPTY` (heartbeat, about every 50 s).
- An update that cannot be applied: reconnect and take a new `FULL`.
- Operations seen: `replace`, `add` (path `...[-]`, also the JSON pointer form `/controls/data/-`), `remove`.
- The first event is a single line of several hundred kB: read chunks, not lines.
- Opening a second stream for an appliance **with the same login** made the server close the first one (observed
  twice, 2026-12-07). The phone app, with its own login, did not close the recorder's stream. So a login must not be
  shared between two clients, and reconnects back off.
- Verbose sections requested: `controls,operations,settings,statistics,service`.
- `GET /Appliances/{id}/AdditionalFeatures/ConsumptionStatistics`: at start, after a cycle, every 6 hours.

## Fields

"Public" values stay as they are: status, program, phase, times, progress, temperature, spin, control.

| Value | MAPPI source | Default source | Entity | Verified |
|---|---|---|---|---|
| TwinDos level 1/2 | settings 480/481 | MAPPI, else public | existing `twindos_1/2_level` | no: 90 % before and after a wash that used 18/9 ml |
| Container state | statistics 19907/19908 | MAPPI | new | codes unknown |
| Detergent in container | settings 455/457 | MAPPI | new | yes |
| Base dose | settings 454/456 | MAPPI | new, diagnostic | yes |
| Detergent used in total | ConsumptionStatistics 19905/19906 | MAPPI | new, `total_increasing`, ml | yes: grew by 18/9 ml with one wash |
| Detergent used by last wash | statistics 19905/19906 | MAPPI | new, ml | yes: 18/9 ml |
| Soiling degree | parameter 292 | MAPPI | new | running washer: present |
| TwinDos choice, cap | 668-670, 46/47 | MAPPI | new | running washer: present; other values not seen |
| Program extras | 143, 146, 147, 152-156, 365, 496, 499 | MAPPI | one list sensor; binary sensors disabled | yes (washer: 365 follows the selection) |
| Detected load (washer) / maximum load of the program | operation details 638 / 478 (g) | MAPPI | new, kg; 0 = unknown | one wash: 638 went 0 to 2 kg after FlexLoad |
| Dryness reached (dryer) | operation detail 660 | MAPPI | new, level name | inferred from two cycles: 2, 3, 5, 6, 7 while drying; ends at 6 for Normal plus, 7 for Extra dry |
| Care prompts and messages | `controls[].notifications` (id, name, type) | MAPPI | one list sensor with our own text per id (user: no binary sensor per case) | yes: dryer 19900 "clean the fluff filter", type INFO, one acknowledgement "OK", added when the door was opened after the cycle; removed at once when OK was pressed on the appliance; ids from the app's enum (blocks 115xx and 199xx) |
| Energy of the running program | operation detail 126 (Wh) | public, else MAPPI | existing `current_energy` | yes, washer and dryer |
| Operating hours, total energy and water | statistics 19, 1, 2 | MAPPI | new, next to the own counters | yes: 1 in Wh (washer and dryer), 2 in ml (washer) |
| Hygiene counter / threshold | statistics 19903/19904 | MAPPI | new | meaning inferred |
| Fault counters | `service.errors` | MAPPI | disabled | yes |
| Other settings | settings | MAPPI | one per id, disabled | yes |
| Wi-Fi, IP, MAC, SSID | settings, controls | never read | none | - |

Existing entity ids and their history must not change. A MAPPI failure only affects MAPPI entities.
Diagnostics show both values and the chosen one, with serials, UUIDs and tokens redacted; network data is
dropped while parsing and never stored.

### Washer cycle (recording of 2026-12-07, 13:47 to 16:00)

| Value | Source | Observed | Meaning |
|---|---|---|---|
| Water so far | operation detail 127 | grows in steps, 38317 at the end | ml: equals the increase in ConsumptionStatistics 127 |
| Energy so far | operation detail 126 | 0, 100, 0, 100 at the start, then fine steps, 384 at the end | Wh: equals the increase in ConsumptionStatistics 126 |
| Consumption forecast | details 128 (energy) / 129 (water) | 22..54 / 45..53, change with program and options | percent (data format), relative |
| Detected load | detail 638 | 0, then 2000 when "FlexLoad" ends and washing starts | grams (data format) |
| Maximum load | detail 478 | changes with the program (9000, 2000, 8000) | grams |
| Duration / start / end | parameters 120 / 307 / 136 | seconds and Unix time, follow the selection | yes |
| Detergent type | parameters 455/457 | same ids as the settings | yes |
| Phase | `currentPhase.id` | 11047 FlexLoad, 11004 washing, 11005 rinsing, 11010 spinning, 11029 anti-crease | yes |

- `ConsumptionStatistics` had the whole cycle 2 minutes after the program end (energy, water, detergent, number of
  runs). It did not include it 11 minutes after the start.
- Settings, TwinDos 480/481 included, did not change.
- Statistics: 19 (operating hours) and 19903 (hygiene counter, +1) changed during the cycle. The rest updates when
  the cycle is over (door opened 6 minutes after the program end, phase 0), not at the program end:

| Statistic | Meaning | This cycle |
|---|---|---|
| 1 / 2 | energy (Wh) / water (ml), total | +384 / +38317 |
| 3 / 4 | energy / water of the last cycle | 384 / 38317 |
| 19905 / 19906 | TwinDos 1/2 used by the last cycle (ml) | 18 / 9 |

## Cycle energy and water in the own counters (agreed 2026-12-07, washer and dryer)

- While the program runs, count the running value (`current_energy` / current water) into the totals.
- Nothing is counted in the first 5 minutes of a cycle: the dryer's detail 126 showed the previous cycle's 511 Wh for
  about 10 s after the start (recording of 2026-12-07, 16:07).
- When the cycle is over, top it up with the appliance's last-cycle statistic (3 energy, 4 water): add only the
  positive difference, so the totals never go down and nothing is counted twice.
- Add it only if the statistic belongs to that cycle (it changed after this cycle ended); otherwise keep the running
  value. "Belongs" = statistics 1/3 (2/4) differ from what they were while the cycle ran.
- Seen so far (one cycle each): washer 384 Wh and 38317 ml in both, dryer 463 Wh running vs 511 Wh statistic.

## Choosing the source in the UI (agreed 2026-12-07)

- Options flow with a menu per appliance (washer and dryer are configured separately), step "Data sources".
- **Every** value of that appliance is listed, so the screen shows everything the integration has. Values that both
  APIs deliver offer `Automatic` (default: preferred source, the other as fallback), `Public API`, `Miele app
  API`; values with one source show only that one.
- Each pair must be checked against real data (units, codes) before it is offered as a choice.
- Changing a selection reloads the entry; entity ids stay the same.

## Remote start

Both appliances, washer and dryer. The manual flow below is the washer's; the dryer's has not been checked yet.

Washer flow from the WQ 1000 operating instructions (M.-Nr. 12 702 871, "Via the app"): switch on, load, select
**Remote control** on the washer, press **Start** (the door locks), fill the detergent drawer if needed, then
select the program and its parameters in the app and start (or set a delayed start). It is listed as a step of
every wash; the manual does not say that it can be left armed permanently. To confirm on the appliance: watch
`mobile_start` after a cycle ends.

Once a program has started, neither program nor parameters can be changed; only cancel.

| | Public API | MAPPI |
|---|---|---|
| Detect that it is armed | `remoteEnable.mobileStart` (existing binary sensor) | same state in the app's model |
| Start / stop / pause | `PUT /devices/{id}/actions` (existing buttons) | app route `PATCH /Appliances/{id}/Controls/{controlId}` |
| Choose a program | `PUT /devices/{id}/programs` (client method exists, not exposed); washer support **not verified** | `Operations` lists about 50 programs with parameters |
| Choose options (extras, soiling, TwinDos) | not expected; **not verified** | parameters in `Operations`; format below, **not tried** |

### Write format (read from the decompiled app 4.20.0; nothing sent yet)

`PATCH /Appliances/{id}/Controls/{controlId}`, JSON body: a list of `{"op", "path", "value"}`; the paths are relative
to the control (the program control has type `WASHING_DRUM`).

| Action | op | path | value |
|---|---|---|---|
| Choose a program | `add` | `/operation/id` | program id |
| Set a program parameter | `add` | `$.operation.parameters[?(@.id==N)].value.value` | new value |
| Run a user request | `add` | `$.supportedUserRequests[?(@.id==N)].execute` | `true` |

User requests: 20 start, 21 stop, 22 pause, 23 abort, 24 finalize, 211 add laundry, 220 save favourite. The control
lists the ones possible right now (washer recording: 20 disappeared and 22, 23 appeared when the program started).
Settings go to `PATCH /Appliances/{id}/Settings` with `op` `replace` (not `add`) and path
`$[?(@.id=='N')].value.value`. Each setting carries `isAdjustable` and `isVisible`; writing one with
`isAdjustable: false` gives HTTP 403 `NOT_ADJUSTABLE` (checked 2026-12-07, dryer setting 187), so the login and the
format reach the setting. A successful write is verified (2026-12-07): dryer brightness (99) 5 -> 1 -> 5, HTTP 204,
the new value is in the next GET and arrives on the open stream, and the user saw the screen darken. Writes of
other value types are not tried.

Writable settings in the integration (agreed 2026-12-07): the allow list `SWITCH_SETTINGS`, `NUMBER_SETTINGS`,
`SELECT_SETTINGS` of `mappi_model.py`, and only while `isAdjustable` and `isVisible`. Never written: 216, 217 (mains),
267 (remote control: could not be switched back on from here), 268 (firmware updates), 275, 489 (PIN), 626 (cloud
stage), 627 (country), 639 (buzzer test), 699, 710 (commissioning), 786 (damper type).

Plan: implement in the integration first (entities to pick program and parameters plus a start action), the
dashboard card later. Check `GET /devices/{id}/programs` first (it is part of the integration's diagnostics
download). Writing through MAPPI breaks the "MAPPI is read-only" rule and needs the user's explicit approval;
any test starts a real machine and needs the user present.

### Program control, verified on the dryer (2026-12-07)

All on `PATCH /Appliances/{id}/Controls/98` with `op` `add`, after the user armed remote start on the dryer (door
closed):

| Step | Result |
|---|---|
| parameter 118 (drying level) | 204; the app showed the new level (user) |
| `/operation/id` 10016 -> 10001 -> 10016 | 202; parameters and duration follow the program |
| user request 20 (start) | 204; phase 11054, requests became 22, 23 |
| user request 23 (abort) | 204; phase 0, requests 220 only, public `mobile_start` off |

- Without arming (door open, public `remote_control` off) a parameter write gave HTTP 502, `APPLIANCE_ERROR`, nothing
  changed. Settings do not need arming.
- Request 20 is listed only while armed; arming is needed again after an abort.
- The washer showed no `WASHING_DRUM` control while idle; its program writes are not tried.

### In the integration (agreed 2026-12-07)

- Programs come from the `operations` section of the stream: visible, selectable, group `STANDARD` or `MAINTENANCE`.
- Program, option and delayed start entities are available only while request 20 is listed (remote start armed).
- The *Start*, *Stop* and *Pause* buttons use requests 20, 23 (else 21) and 22 when listed, else the public API.
- Delayed start, read from the app 4.20.0, **not tried on an appliance**: parameter 395 holds the mode (`NONE`,
  `STARTCONFIG_ABSOLUTE_START`, `STARTCONFIG_ABSOLUTE_END`), 307 the start time, 136 the finish time. The app writes
  the mode first, then the time. A time is Unix seconds when the parameter's `maxValue` is above 1 000 000 (washer),
  else seconds from local midnight, beyond 86400 for tomorrow (dryer); `minValue` is the appliance's "now". The
  SmartStart modes (parameters 391, 392) are not offered.

## Dryer

- Same sources and the same treatment as the washer.
- Energy: `operation.details[126]` grows during the cycle (463 Wh at 100 % in the recording of 2026-12-07).
  Agreed: use it for the existing `current_energy`, so `energy_total` and long-term statistics start counting.
- Statistics 19 (operating hours), 1 (energy total, Wh) and 3 (energy of the last cycle, Wh). 1 and 3 update when
  anti-crease ends and the cycle is over (1 h 50 min after the program end), not at the program end: 3 went from 465
  to 511 and 1 grew by exactly 511. Operating hours went from 23 to 24 during the cycle.
- Statistic 3 (511 Wh) is higher than the last value of detail 126 (463 Wh): the detail stops at the program end, so
  the rest is probably used during cooling and anti-crease.
- After the end the phase goes from comfort cooling (11055) to anti-crease (11029) about 20 minutes later.
- `ConsumptionStatistics` is empty for the dryer. Drying level is parameter 118.

- Second recorded cycle (2026-12-07 16:07): detail 126 ended at 355 Wh at the program end; when the door was opened
  (17:46) statistic 3 became 391 and statistic 1 grew by exactly 391. The top-up rule holds.

## The only source (0.7.0)

Entities keep the status codes and keys of the 3rd party API. Translation in `mappi_model.public_state`:

| Value | From | Checked against |
|---|---|---|
| status 3 (programmed) / 2 | control 98 status 1000 with / without a program | recordings |
| status 5, 6, 9, 4 | 1002, 1003, 1006, 1001 | recordings: 1002, 1006; app code: the others |
| status 5 or 7 | 1004 ("completed"): 5 in a cooling or anti-crease phase, else 7 | dryer cooling and anti-crease; washer anti-crease assumed alike |
| status 1 / 2 without control 98 | appliance list `state.overall` OFF / anything else | one answer of the list |
| status 8, 255 | list FAILURE or device control status 8; list NOT_CONNECTED / DISCONNECTED | app code only |
| remaining time | detail 339, seconds, rounded up; 0 once "completed" | recordings |
| door | device control, attribute 107 | recordings |
| delayed start | parameter 307 while status 4 | app code only |
| remote control | list `isRemoteControlActivated`, else setting 267 | one answer of the list |
| mobile start | user request 20 listed | recordings |
| notification | any entry in `notifications` | dryer 19900 |
| drying level, temperature, spin | parameters 118, 323, 294 (323 = 0, cold, is shown as unknown) | recordings |
| forecasts | details 128, 129 (percent) | not compared with the 3rd party API |
| power on / off | request 1 of control 5 / request 2 of control 1 | listed in data, never sent |

- `program_key` / `phase_key`: from the app's English name with a few overrides (`PROGRAM_KEYS`, `PHASE_KEYS`).
  The 3rd party API's names of programs never run are **not known**, so their keys are assumptions. Keys of cycles
  already recorded are taken from the stored history.
- Of the network control `COM_BASE` only the user requests are kept.
- The appliance list is followed as a stream; only `id`, `ident`, `state` of an entry are kept. **Not verified:**
  its updates and their paths, and whether it coexists with the appliance streams. After 4 streams closed early
  within an hour it is polled every 15 minutes.
- `cycle_data_ready` fires when statistics 3 / 4 of the finished cycle arrive.
- Gone with the 3rd party API: `lastUsedPrograms`, failure details, program type, measured temperature, Smart Grid,
  `miele_cloud_new_data`.
- Not verified at all: failures, power on / off, pause, delayed start, a real Home Assistant, the config flow
  login against Miele.
