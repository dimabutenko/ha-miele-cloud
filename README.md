# Miele Cloud for Home Assistant

Custom integration for Miele appliances over the official **Miele 3rd party cloud API** (v1.1), with
**push updates over SSE**. Built for the new appliance generation (WQ1000 washer, TQ1000 dryer), which
exposes almost nothing locally but reports everything to the Miele cloud.

Own OAuth application, no Nabu Casa account linking needed.

## What you get (per washer / dryer / dishwasher)

| Entity | Notes |
|---|---|
| Status | off, in use, paused, end of cycle, failure, ... |
| Program, Program phase | names come from the cloud (English), raw ids in attributes |
| Remaining time, End time, Delayed start | minutes / timestamps |
| Progress, Cycle start | estimated, see below |
| Spin speed (washer), Drying level (dryer) | diagnostic |
| Last cycle: program, start, end, duration, energy, water | own history merged with `lastUsedPrograms`, last 5 cycles in attributes |
| Totals: running time, energy, water (+ initial values) | lifetime counters for statistics graphs and the Energy dashboard, see below |
| Cycle (event entity) | one event per finished cycle with all its details, see below |
| Door, Failure, Notification, Remote control, Mobile start, Crease guard | binary sensors (*Crease guard*: the drum still turns now and then until you confirm on the appliance; the cycle is already finished) |
| Start, Stop, Pause, Power on, Power off | buttons, available only when the action is offered (with the app login: start, stop and pause go through the app API when it offers them) |

Updates arrive over the SSE stream (`/devices/all/events`, about once a minute while a program runs);
a poll every 5 minutes is only a fallback.

### How the cycle time is tracked

The cloud API has neither the start time nor the total duration of a program, and `elapsedTime` is empty on the
new generation. So the integration keeps its own record (persisted in `.storage`, it survives restarts):

- **Start**: the moment the status turns to "in use", from the SSE push. `Cycle start` has a `start_source`
  attribute: `transition` (seen live), `estimated` (Home Assistant was away, derived from the typical duration of
  the program), `late` or `unknown`.
- **Server correction (washers)**: after a cycle, `lastUsedPrograms` gives the exact start/end and the
  consumption; the own record is replaced by it and the push latency is stored.
- **Own history (dryers)**: the cloud keeps no history for dryers, so every cycle is recorded (program, start, end,
  duration, phases, time added by the dryer). The median of past runs is the *typical duration* of a program.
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
| Energy total | kWh | washers, dishwashers, and the dryer with the app login; feeds the Energy dashboard (add it as an individual device) |
| Water total | L | washers and dishwashers |

and the figures of the last cycle: *Last cycle program, start, end, duration, energy, water* (the last five cycles are in
the attributes).

The totals grow while a program runs (not in its first five minutes, when the figures may still be those of the previous one).
Consumption values are calculated by the appliance, not measured. In the public API **only the washer reports consumption**;
the dryer's energy needs the app login (below).

### The appliance's own counters: type them in once

The cloud API does not tell the lifetime figures that the appliance shows in its own menu (operating hours, total energy,
total water). Type in **what the appliance shows now**, and the totals continue from there instead of from zero. Each
appliance has the entities *Appliance running time* (all), *Appliance energy* and *Appliance water* (washers, dishwashers)
in its configuration section (*Settings > Devices > the appliance*).

- Read the menu of the appliance and type the figures in, when the appliance is **not in the middle of a cycle**.
- You do not have to subtract anything: the integration knows what it has already counted (including the cycles the cloud
  remembered at the setup, which the appliance's figure already contains) and sets the offset itself, so that the total equals
  your figure at that moment and grows from there.
- Do it once. Typing a new figure later re-anchors the total (it can go down, which Home Assistant reads as a meter reset).
- The dryer has no *Appliance energy* entity to type a figure into; with the app login its own counter is the sensor
  *Appliance energy total*.
- The running time is the program time (start to the end of the program); the appliance's own "operating hours" may count
  slightly differently (for example the crease guard of a dryer), so expect a small difference over time.

### What is kept in Home Assistant's history

| What | Where | How long |
|---|---|---|
| `*_total` sensors, progress, last cycle duration | long-term statistics (state class) | forever |
| **External statistics** `miele_cloud:<serial>_runtime / energy / water` | long-term statistics, bucketed by the hour each cycle **ended** | forever |
| Cycle events (the *Cycle* entity), last-cycle sensors | recorder history and logbook | `purge_keep_days` of the recorder (10 by default; raise it if you want more) |

The `*_total` sensors are recorded when their value changes, so a cycle the cloud reports late, or one that happened while
Home Assistant was down, lands on the hour it was *noticed*. The **external statistics** fix that: the integration keeps an
hour-by-hour ledger of what each cycle used and writes it with the real time of the cycle (also the cycles the cloud still
remembers when you first install the integration). Their `sum` is what was consumed since the setup, their `state` the
meter reading including the initial value. Use them in the Energy dashboard (individual devices) or a statistics graph:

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
by themselves, so a later recalculation by the cloud can not be mistaken for a meter reset.

### The Cycle event

Every appliance has a *Cycle* event entity. Its attributes hold the details of the cycle: program (and `program_key`),
`started_at`, `ended_at`, `released_at`, `duration_minutes`, `start_source` / `end_source`, `first_estimate_minutes`,
`extensions` (time the dryer added), `energy_kwh`, `water_l` and the phases with their times.

| Event | When |
|---|---|
| `cycle_finished` | the cycle was recorded (the appliance was released); the energy and water are not known yet |
| `cycle_data_ready` | about a minute later: the cloud delivered the exact start and end and the consumption (washers) |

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

Cycles the cloud still remembers at the first start are counted and put in the statistics, but no events are raised for them.
The cloud also keeps entries of a few seconds (a glitch of the appliance, with the consumption of a whole wash); they are
not cycles and are ignored.

### Consumption of the running program

Washers (and dishwashers) report the consumption of the selected or running program so far in `ecoFeedback`: the sensors
*Current energy* and *Current water* (the calculated values the appliance itself shows; the relative forecast of the program is
in their `forecast` attribute). They start from 0 with every program, so there is no state class: use the totals and the
statistics for sums. *Target temperature* is the temperature selected for the program (it does not rise during the wash; the
real water temperature is not reported).

### Everything the API defines is there, even when it is empty

The entities exist for every field the API defines for these appliances, also when the cloud returns nothing today (they show
*unknown*): *TwinDos 1 / 2 level* (the API has `fillingLevels`, but returns `null` for the WQ1000 even with the washer on; the Miele
app gets the levels another way, and there is no dose per wash), *Energy forecast*, *Water forecast*, *Temperature* (measured),
*Program type*, *Smart Grid*, *Failure message* (filled while the appliance reports a failure), the dryer's *Current energy* and
*Energy total*. The day Miele starts to report one of them, it simply shows up.

### The `miele_cloud_new_data` event

So that you do not have to look: the integration remembers which of these fields were always empty, and when one of them carries
data for the first time it fires the event `miele_cloud_new_data` (once per field) with `device`, `serial`, `type`, `model`, `field`
(e.g. `filling.twinDosContainer1FillingLevel`) and `value`. What to do with it is up to you, for example a message to a chat:

```yaml
triggers:
  - trigger: event
    event_type: miele_cloud_new_data
actions:
  - action: notify.notify
    data:
      message: "Miele API: {{ trigger.event.data.field }} for {{ trigger.event.data.device }} = {{ trigger.event.data.value }}"
```

The first look at a field (after the setup) only records what is already there. The watched fields are the empty ones above, the
TwinDos and other fill levels, the energy profile of the cycle history (`energyMonitoring`) and the failure details.

### The `miele_cloud_unknown_id` event

A program or a program phase has a numeric id. When one shows up that is not in the lists of `const.py` (`KNOWN_PROGRAM_IDS`,
`KNOWN_PHASE_IDS`), the integration fires `miele_cloud_unknown_id` once per id with `device`, `serial`, `type`, `model`, `kind`
(`program` or `phase`), `id` and `name` (the name the API gave, in your language). It is meant for a message "go and look what this
is on the appliance", so the id can be named in your dashboards and added to the lists. A phase is announced only while the
appliance is in a cycle (status in use, pause or end of program); waiting states such as "Start Automatically" (id 11044) are not.

## Miele app API (optional)

The options of the integration offer a second login: to the API the Miele app itself uses, which knows more than the
public one (TwinDos, program options, settings, counters). It is **undocumented** and may change without notice. The
only things written through it are what you change or press yourself (settings, program control), and a failure there
does not touch anything from the public API. The login was tried only with a Polish account.

What it adds, per appliance, as far as the appliance reports it:

- TwinDos: fill level and dispensing quantity (as numbers you can change, which replace the sensors *TwinDos 1 / 2
  level*), detergent, container state (a raw code), detergent used by the last wash and in total;
- the selected program: maximum load, the load the washer detected, the dryness the dryer has reached so far, soiling degree, TwinDos selection, cap, extras (one list; one switch-like sensor each, disabled);
- the dryer's *Current energy*, and with it its *Energy total*; after a cycle the totals are topped up with the appliance's own
  figure for that cycle;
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

*Settings > Devices & services > Miele Cloud > the three dots > Download diagnostics* gives the raw answers of the Miele API for
every appliance (`/devices/<serial>`, `ident`, `state`, `actions`, `programs`, `lastUsedPrograms`, `fillingLevels`,
`failureDetails`, the short list) together with the stored cycle data, offsets and totals. No tokens or network data are included, and serial numbers are replaced. It is
the quickest way to see what the cloud really reports for your appliances.

## Known limits of the cloud API

- Names: the integration keeps its own catalogue in `custom_components/miele_cloud/names/` (English as the Miele app
  words it, Russian translated from that English): programs, phases, values and appliance messages of washers and
  dryers. Choose it with the option *Language of names* (`en`, `ru`); `program_id`, `phase_id`, `program_key` and
  `phase_key` do not depend on it. A code the catalogue does not have keeps Miele's text. With another language (pl,
  de, da, es, fr, it, nb, nl) program and phase names are Miele's own.
- `ecoFeedback` (live water/energy of the running cycle) is reported by the washer only, not by the dryer;
  per finished cycle the consumption comes from the history (calculated values, not measured).
- Starting a program (`PUT /programs`) needs the appliance set to *MobileStart* and is not exposed yet.
- Miele does not give support for API based development.

## Development

```
python -I tests/test_model.py
python -I tests/test_mappi.py
```

`model.py` and `mappi_model.py` have no Home Assistant imports and hold the parsing and progress logic.

## License

MIT, see [LICENSE](LICENSE).
