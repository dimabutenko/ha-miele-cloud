# Miele Cloud for Home Assistant

Custom integration for Miele appliances over the **cloud API of the Miele app**, with **push updates**. Built for
the new appliance generation (WQ1000 washer, TQ1000 dryer), which exposes almost nothing locally.

The API is **undocumented**: Miele may change it without notice, and the integration stops working until it is
adapted. It was tried with one washer, one dryer and a Polish account. No developer account is needed: you log
in with your Miele account.

## Setup

1. Install through HACS (custom repository) or copy `custom_components/miele_cloud`, restart Home Assistant.
2. *Settings > Devices & services > Add integration > Miele Cloud*, enter the country of your Miele account.
3. Open the login link in a desktop browser with the developer tools (F12, tab *Network*) open, log in, and paste
   the address starting with `miele://oauth2-code/` that the browser could not open.

If Miele rejects the login later, Home Assistant asks you to log in again.

### Coming from a version with the 3rd party API (0.6 and older)

The existing entry is kept, with its entities, history, totals and statistics; Home Assistant asks you to log in
once (the steps above). The stored token of the 3rd party API is deleted, so going back to an older version needs a
backup of Home Assistant. Application credentials you added for the integration can be removed.

What is gone, because the app API has no such data:

- the history of finished cycles from the cloud: cycles are recorded by the integration only, and a cycle that
  happened while Home Assistant was down is missing from the cycle records;
- the entities *Programme type*, *Temperature* (measured), *Failure message* and *Smart Grid* (they stay in the
  registry as unavailable until you delete them);
- the event `miele_cloud_new_data`.

## What you get (per washer / dryer / dishwasher)

| Entity | Notes |
|---|---|
| Status | off, in use, paused, end of cycle, failure, ...; `status_raw` has the codes of Miele's 3rd party API |
| Program, Program phase | ids and the stable keys `program_key` / `phase_key` in attributes |
| Remaining time, End time, Delayed start | minutes / timestamps |
| Progress, Cycle start | estimated, see below |
| Spin speed, Target temperature (washer), Drying level (dryer) | of the selected program |
| Current energy / water, Energy / water forecast | of the running program |
| Last cycle: program, start, end, duration, energy, water | own history, last 5 cycles in attributes |
| Totals: running time, energy, water (+ initial values) | lifetime counters for statistics graphs and the Energy dashboard, see below |
| Cycle (event entity) | one event per finished cycle with all its details, see below |
| Door, Failure, Notification, Remote control, Mobile start, Crease guard | binary sensors (*Crease guard*: the drum still turns now and then until you confirm on the appliance; the cycle is already finished) |
| Start, Stop, Pause, Power on, Power off | buttons, available only while the appliance offers the action |

Updates arrive over one event stream per appliance and one for the list of appliances.

**Not verified on real data:** updates of the appliance list (which tells *off* from *on* and carries the remote
control flag) and whether its stream lives beside the appliance streams (if streams keep being closed, the list
is asked every 15 minutes instead); failures; power on / off; pause; delayed start.

### How the cycle time is tracked

The API gives no usable history, so the integration keeps its own record (persisted in `.storage`, it survives
restarts):

- **Start**: the moment the status turns to "in use". `Cycle start` has a `start_source` attribute: `transition`
  (seen live), `estimated` (Home Assistant was away, derived from the typical duration of the program), `late` or
  `unknown`.
- **History**: every cycle is recorded (program, start, end, duration, phases, time added by the dryer). The median
  of past runs is the *typical duration* of a program.
- **Progress** = elapsed / (elapsed + remaining). The dryer may add time when the laundry is still damp; the
  progress is then recalculated honestly (and `extensions` counts these events) instead of freezing at 99 %.
- **A dryer's cooling is a phase of the cycle.** After the remaining time reaches 0:00 a dryer keeps cooling the laundry (phase
  *Comfort cooling*) and does not release the door. The program is "ended" at 0:00 (progress 100 %), but the cycle is *finished*
  (*Program finished* turns on) only when the appliance leaves the cooling phase (or the status says "end of program"). The
  cycle's duration includes the cooling; the event and the record keep the parts: `program_minutes`, `cooling_minutes`,
  `program_ended_at`. While it cools, *Running* stays on.
- **End time** is anchored at the minute the remaining time last changed, not at the moment the push arrived, and
  corrected by the median error of the last cycles. If the appliance overruns its own estimate the end time becomes
  unknown instead of wrong.
- If Home Assistant was down while a cycle ended, the end is taken from the last known prediction.

## Statistics, totals and history

Per appliance there are lifetime counters (`total_increasing`, so Home Assistant keeps long-term statistics for them):

| Entity | Unit | Notes |
|---|---|---|
| Running time total | h | attributes: averages over the recorded cycles and the same per program (count, average minutes, energy, water) |
| Energy total | kWh | washers, dryers, dishwashers; feeds the Energy dashboard (add it as an individual device) |
| Water total | L | washers and dishwashers |

and the figures of the last cycle: *Last cycle program, start, end, duration, energy, water* (the last five cycles are in
the attributes).

The totals grow while a program runs (not in its first five minutes, when the figures may still be those of the previous
one) and are topped up with the appliance's own figure for the cycle when it arrives. Consumption values are calculated by
the appliance, not measured.

### The appliance's own counters: type them in once

The totals count from the setup on. Type in **what the appliance shows now** in its menu (operating hours, total energy,
total water), and the totals continue from there instead of from zero. Each appliance has the entities *Appliance running
time* (all), *Appliance energy* and *Appliance water* (washers, dishwashers) in its configuration section
(*Settings > Devices > the appliance*).

- Read the menu of the appliance and type the figures in, when the appliance is **not in the middle of a cycle**.
- You do not have to subtract anything: the integration knows what it has already counted and sets the offset itself, so
  that the total equals your figure at that moment and grows from there.
- Do it once. Typing a new figure later re-anchors the total (it can go down, which Home Assistant reads as a meter reset).
- The dryer has no *Appliance energy* entity to type a figure into; its own counter is the sensor *Appliance energy
  total*.
- The running time is the program time (start to the end of the program); the appliance's own "operating hours" may count
  slightly differently (for example the crease guard of a dryer), so expect a small difference over time.

### What is kept in Home Assistant's history

| What | Where | How long |
|---|---|---|
| `*_total` sensors, progress, last cycle duration | long-term statistics (state class) | forever |
| **External statistics** `miele_cloud:<serial>_runtime / energy / water` | long-term statistics, bucketed by the hour each cycle **ended** | forever |
| Cycle events (the *Cycle* entity), last-cycle sensors | recorder history and logbook | `purge_keep_days` of the recorder (10 by default; raise it if you want more) |

The `*_total` sensors are recorded when their value changes. The **external statistics** are written from an
hour-by-hour ledger the integration keeps, so they survive a purge of the recorder. Their `sum` is what was consumed since
the setup, their `state` the meter reading including the initial value. Use them in the Energy dashboard (individual
devices) or a statistics graph:

```yaml
type: statistics-graph
title: Washer: energy per cycle
chart_type: bar
period: hour # the exact hour of each cycle; kept forever
days_to_show: 60
stat_types: [change]
entities:
  - miele_cloud:<serial>_energy # your appliance's serial number
```

The serial number is in the device information; the statistic ids are listed in *Developer tools > Statistics*.

For "this month" style counters, wrap a total in a *Utility meter* helper (monthly cycle). The counters never go down
by themselves.

### The Cycle event

Every appliance has a *Cycle* event entity. Its attributes hold the details of the cycle: program (and `program_key`),
`started_at`, `ended_at`, `released_at`, `duration_minutes`, `start_source` / `end_source`, `first_estimate_minutes`,
`extensions` (time the dryer added), `energy_kwh`, `water_l` and the phases with their times.

| Event | When |
|---|---|
| `cycle_finished` | the cycle was recorded (the appliance was released); energy and water as counted while it ran |
| `cycle_data_ready` | the appliance's own consumption figures for the cycle arrived (usually when the door is opened) |

```yaml
# example: tell how much the wash used
triggers:
  - trigger: state
    entity_id: event.bathroom_miele_washing_machine_cycle
conditions:
  - "{{ trigger.to_state.attributes.event_type == 'cycle_data_ready' }}"
actions:
  - action: notify.notify
    data:
      message: >
        {{ trigger.to_state.attributes.program }}: {{ trigger.to_state.attributes.water_l }} L,
        {{ trigger.to_state.attributes.energy_kwh }} kWh
```

### The `miele_cloud_unknown_id` event

A program or a program phase has a numeric id. When one shows up that is not in the lists of `const.py` (`KNOWN_PROGRAM_IDS`,
`KNOWN_PHASE_IDS`), the integration fires `miele_cloud_unknown_id` once per id with `device`, `serial`, `type`, `model`, `kind`
(`program` or `phase`), `id` and `name` (the name the API gave, in your language). It is meant for a message "go and look what this
is on the appliance", so the id can be named in your dashboards and added to the lists. A phase is announced only while the
appliance is in a cycle (status in use, pause or end of program); waiting states such as "Start Automatically" (id 11044) are not.

## Settings, counters and program control

The only things written to Miele are what you change or press yourself (settings, program control, buttons).
Per appliance, as far as the appliance reports it:

- TwinDos: fill level and dispensing quantity (as numbers you can change, which replace the sensors *TwinDos 1 / 2
  level*), detergent, container state (a raw code), detergent used by the last wash and in total;
- the selected program: maximum load, the load the washer detected, the dryness the dryer has reached so far, soiling degree, TwinDos selection, cap, extras (one list; one switch-like sensor each, disabled);
- *Appliance messages*: everything the appliance asks for (clean the filter, hygiene wash, refill TwinDos, ...) in one list;
- the appliance's own counters: operating hours, total energy and water, hygiene counter, faults (disabled);
- every setting that cannot be changed from here as a read-only sensor (disabled);
- **settings you can change**, under *Configuration* on the device page, as switches, numbers and lists: sounds and
  volumes, display, door, crease guard, water hardness, TwinDos doses, dryness adjustment and so on. Only settings of a
  fixed list that the appliance marks as visible and adjustable; service and factory values are never written. One
  that cannot be changed at the moment is unavailable. Writing was verified on a real appliance with the display
  brightness only.
- **program control**: *Programme*, its options (temperature, spin speed, drying level, soiling, TwinDos, cap, extras)
  and a delayed start (*Delayed start*, *Start at*, *Finish at*: a time within the next 24 hours), then the *Start*
  button. These work only while **remote control is armed on the appliance** (on the washer: select *Remote control*,
  press *Start*); otherwise, and while a program runs, they are unavailable. An option the selected program does not
  have is unavailable too. Verified on a real dryer: program, drying level, start, stop. **Not yet verified:** any
  write to a washer, pause, delayed start. SmartStart is left to the app.

*Appliance messages* has the texts in its attribute `messages` (in the language of the integration's names, else after the language of Home Assistant). To be
told about each new one (replace the entity and the notify action with yours):

```yaml
triggers:
  - trigger: state
    entity_id: sensor.miele_tumble_dryer_appliance_messages
variables:
  new: >
    {% set old = (trigger.from_state.attributes.messages if trigger.from_state else none) or [] %}
    {{ (trigger.to_state.attributes.messages or []) | reject('in', old) | list }}
conditions:
  - "{{ new | count > 0 }}"
actions:
  - action: notify.notify
    data:
      message: "{{ trigger.to_state.attributes.friendly_name }}: {{ new | join(', ') }}"
```

Names of values (detergents, soiling, extras, lists of settings) come with the integration in English and Russian
(see *Names* below); with another language chosen they are the ones Miele sends.

## Diagnostics

*Settings > Devices & services > Miele Cloud > the three dots > Download diagnostics* gives, for every appliance, the
tree the app API delivered, the state made of it, and the stored cycle data, offsets and totals. No tokens or network
data are included, and serial numbers and UUIDs are replaced.

## Names and known limits

- Names: the integration keeps its own catalogue in `custom_components/miele_cloud/names/` (English as the Miele app
  words it, Russian translated from that English): programs, phases, values and appliance messages of washers and
  dryers. Choose it with the option *Language of names* (`en`, `ru`); `program_id`, `phase_id`, `program_key` and
  `phase_key` do not depend on it. A code the catalogue does not have keeps Miele's text. With another language (pl,
  de, da, es, fr, it, nb, nl) the names are Miele's own.
- Miele gives no support and no promise for this API.

## Development

```
python -I tests/test_model.py
python -I tests/test_mappi.py
```

`model.py` and `mappi_model.py` have no Home Assistant imports and hold the parsing and progress logic. Notes on the
API are in [docs/mappi.md](docs/mappi.md).

## License

MIT, see [LICENSE](LICENSE).
