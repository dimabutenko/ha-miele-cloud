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
| Last cycle: program, start, end, energy, water | own history merged with `lastUsedPrograms`, last 5 cycles in attributes |
| Door, Failure, Notification, Remote control, Mobile start | binary sensors |
| Start, Stop, Pause, Power on, Power off | buttons, available only when the API offers the action |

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
- **End time** is anchored at the minute the remaining time last changed, not at the moment the push arrived, and
  corrected by the median error of the last cycles. If the appliance overruns its own estimate the end time becomes
  unknown instead of wrong.
- If Home Assistant was down while a cycle ended, the end is taken from the last known prediction.

## Setup

1. Create a free developer account and client credentials at
   <https://www.miele.com/developer/get-involved> (you need a Miele account with your appliances in the app).
2. Install through HACS / the Marketplace: *Add from link* with this repository URL, category *Integration*.
   Restart Home Assistant.
3. *Settings > Devices & services > Application credentials*: add credentials for **Miele Cloud**
   (client ID and client secret).
4. *Add integration > Miele Cloud*, log in to your Miele account and share the appliances.
5. For the cycle history, give the *appliance statistics* consent in the Miele app
   (the API answers 403 `MISSING_CONSENT` otherwise).

## Known limits of the cloud API

- Program and phase names can be localised (option *Language of program names*: en, pl, de, da, es, fr, it, nb, nl);
  statuses stay English (translated by the integration).
- `ecoFeedback` (live water/energy of the running cycle) is empty on WQ1000/TQ1000;
  consumption is available per finished cycle (calculated values, not measured).
- Starting a program (`PUT /programs`) needs the appliance set to *MobileStart* and is not exposed yet.
- Miele does not give support for API based development.

## Development

```
python -I tests/test_model.py
```

`model.py` has no Home Assistant imports and holds the parsing and progress logic.

## License

MIT, see [LICENSE](LICENSE).
