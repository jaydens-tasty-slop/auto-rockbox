# Battery runs

How long a player lasts on stock and on Rockbox, and the discharge curve
that Rockbox's battery percentage needs. A run takes 15-25 hours, so a sloppy
setup wastes a day: fix the conditions first, then run.

## What to run

| Run | Firmware | Output |
|---|---|---|
| S-A | stock | wired: headphone jack into the PC's Line In |
| S-B | stock (if it has Bluetooth) | A2DP to the PC |
| R-A | Rockbox release + battery logger | wired |
| R-B | Rockbox release + battery logger (if the port ships BT) | A2DP to the PC |

Do one run each, in the order S-A, R-A, S-B, R-B. Run a pair a second time
only if its results disagree with expectations: two runs of the same setup
differ by a few percent anyway. For a release, use the matrix as written in
[release.md](release.md).

## The person at the player

Some of the setup is physical, and the agent cannot do it or see it (the
webcam may not show the player). Before the first run, ask the user to set
up, and to confirm, each of these. Do not start a run on an assumption:

- **Splitter and headphones**: the player's jack into a splitter, with the
  headphones on one side and the cable to the PC's Line In on the other. A
  dev rig often has the jack straight into Line In (no load), so check this
  before every A run, not only the first.
- **USB out**: unplugged at the start of the run and left out until it
  ends. Tools can stop the charger, but only a person can take VBUS away.
- **Power off, rest, power on**: after the charge, at the player.
- **The speaker silent**: with the headphones in, ask the user to confirm
  the speaker plays nothing. Some stock players misdetect headphones while
  USB is in and play on the speaker (an M7 on the power meter did): such a
  run can't be compared with a headphone one. A metered stock run is on USB
  by definition, so check every time, and note that its current includes
  the charger until the charge ends. Some stock players put the speaker
  signal on the jack while USB is in (a mono feed, L/R correlation 1.0 on
  Line In) and have no setting to stop it: such a player can only be
  baselined by a rundown off USB.
- **Stock's own settings and Play**: stock has no dev shell, so its volume
  step, repeat mode, backlight, Bluetooth and the start are pressed by hand.
  Give the user the exact steps, and read the level on Line In while they
  try volume steps.
- **The room and the PC's place**: temperature, no sun or heater; in
  Bluetooth runs the PC 1 m away.

## Fixed conditions

Write these down in the port's results file before the first run, and keep
them identical for every run:

- **Music**: one folder of CBR MP3s (128 kbit/s, 44.1 kHz, no album art, about
  2 hours), copied to every card as `/battery/`, on repeat all with shuffle
  off. Use real music, not a tone: a decoder's load depends on the signal.
  The folder's first file is the level tone (`arb media`'s `tone.mp3`, as
  `00.mp3`): every pass of the playlist then proves the run's level.
- **Level**: play the level tone and set each firmware's volume step so
  Line In reads the same RMS within 0.5 dB (`arb linein analyse`). Note the
  step numbers and that RMS: it is `bench watch --tone`. Line In stays at
  unity gain for the whole session. A check before the start does not prove
  the run's level. One TS17 run played a whole day 10 dB quiet: Rockbox
  keeps the volume in `.rockbox/.resume.cfg`, which loads after
  `config.cfg`, so a `volume:` line written only into `config.cfg` is
  overridden. Set it on the player, or in `.resume.cfg` too.
- **Load**: the same real headphones (about 32 ohm) on a splitter together
  with Line In. A line input alone barely loads the amplifier.
- **Display**: the shortest backlight timeout, the same brightness, and the
  playing screen left on. EQ, crossfade and ReplayGain off.
- **Radio**: Bluetooth off in wired runs. In Bluetooth runs, the PC sits at a
  fixed distance (1 m).
- **Charge**: charge to the charger's own full event, unplug, power off, and
  rest 30 minutes before starting. Never start above the full point.
  Flashing tools that leave the charger on in the boot ROM's USB mode
  overcharge the cell, which makes that run look long.
- **Room**: note the temperature. No sun, no heater.
- **USB**: unplugged for the whole run (VBUS would power and charge it).
- **PC**: hold off suspend for the whole run
  (`systemd-inhibit --what=sleep:idle --mode=block sleep 108000`).

## Start, watch, stop

Wired:

```
arb linein serve --level-log build/battery/linein-RA1.csv   # leave running
arb bench watch build/battery/linein-RA1.csv --tone -35.8   # start before Play
# play /battery/ from its first file, the tone
```

`bench watch` prints t0 (the first loud second), then the level of every
play of the tone: at the start and once per pass of the playlist, so a
volume change mid-run shows too. It exits 3 and rings the attention cue if
a tone is more than 1 dB off `--tone`, or if no tone plays in the first 2
minutes. Stop the run then, fix it and start again: a run at another level
cannot be compared. Otherwise it exits 0 at the end with the hours.
`bench end` reports the end alone.

Bluetooth: route the player's stream into a null sink, so nobody hears it
and the level log has something to read.

```
pactl load-module module-null-sink sink_name=battnull
arb bench bt-watch AA:BB:CC:DD:EE:FF build/battery/bt-conn-RB1.csv --sink battnull
arb bench level-log battnull.monitor build/battery/bt-level-RB1.csv
```

`bt-watch` exits 0 when the player stops answering (the run is over) and 2
when it drops and comes back (a range problem: check the run). Stock players
often cannot reconnect by themselves, so it pages them for 5 minutes after a
drop.

The run ends at the player's own power-off. Hours = the last loud second
minus t0, from the host's logs. A log gap (the PC suspended, a logger
restart) is fine if the player was playing on both sides of it. Note it in
the results.

## Rockbox's own log

A plugin cannot log a battery run: a resident plugin holds the memory the
codec needs. Build the release configuration with the port's battery logger
switched on instead (`YP3_BATTLOG` on the YP3: `apps/yp3_battlog.c`). It is a
small core thread that runs only if `/battlog.csv` exists on the card (an
empty file arms it). Once a minute it appends `uptime_s,mv,level,playing,
charging,cpu_mhz` with open/append/close, so a cut loses at most a minute.
It also writes a line at power-off with the reason, and a header per boot.
Without the switch, the logger build equals the release build.

A port without that logger: add one first, in the same shape. It is the only
way to tell a clean power-off at the cutoff from a brown-out.

## Turning a run into tables

- `arb bench curve build/battery/battlog-RA1.csv --from-mv 4075` builds the 11
  entries of `percent_to_volt_discharge`: for each 10% of the time remaining,
  it takes the median millivolts over ±2 minutes. Start the clock where
  playback first reads the voltage of a normal full charge, so a run started
  above full still gives a normal table.
- The charge table (`percent_to_volt_charge`) comes from a charge log: the
  charging reading at each 10% of the charge time. On the YP3,
  `arb yp3 charge-log` charges from the ROM USB state as stock does. It
  pauses every 10 minutes for a near-rest reading.
- Readings at rest sit above readings under playback load (on the YP3, about
  72 mV). If the port shows a percentage while plugged in, it needs a rest
  table too.
- Check `battery_level_disksafe` and `battery_level_shutoff` against the last
  minutes of the log. Match stock's cutoff unless you have a reason not to.

## Short measurements

To compare the current of different features in minutes rather than a day,
use a USB power meter on VBUS. Run a dev build with charging switched off,
and take 60-second means per state (menu idle, wired playback, Bluetooth
playback, CPU boosted). First check that the reading changes with load, which
shows the system really runs from VBUS. These numbers rank features against
each other. They do not replace the full runs.

### The FNB58 meter

`arb fnb58` reads a FNIRSI FNB58 over its own USB-C data port (udev rule:
the port's `tools/udev/70-fnb58.rules`). The meter sits inline on the
player's USB cable; its data cable stays in the PC.

```
arb fnb58 read 5                                  # a 5 s mean: V, mA, mW, D+/D-, C
arb fnb58 log --label m7-stock --until 13:00      # CSV a row a second + .json summary
```

- `log` writes under `[fnb58] dir` (default `analysis/fnb58`). The summary
  gives the mean draw, mAh, mWh, bad packets and reopens. If its host time
  runs well ahead of its sample time, packets were lost.
- **One PC session per meter power-up.** The meter's stream starts on the
  first open after it powers up. Once a session has stopped it, no later
  open restarts it, and a stream left running with no one reading freezes
  the whole meter, display included (both seen 12/10). So a run is one
  `log`, held to its end. A move to another player power-cycles the meter
  (data cable and inline side out, then in). `--after-replug` waits for
  that, at a new USB address, before it opens. A frozen meter still passes
  power through: the player behind it stays up.
- Unattended: `--wait S` waits for the meter, `--until HH:MM` stops on the
  clock. `--reopen S` (default 600) reopens only a meter that came back at
  a new USB address; `--reopen 0` makes a drop end the run. Keep the meter's
  own on-device recording as the backup for a run that matters.
- One user at a time: the command holds the `fnb58` lease. `--player NAME`
  records which player is on the meter: a target's `player` (default its
  name; boards that share a target, like the SL6801s, set their own). While the lease holds, that target's
  USB port is `[fnb58] port` (the hub port the meter's inline side plugs
  into), so nobody repins it per swap. Don't move the meter under a running
  tool: its lock stays on the port it started on.
- High speed through the meter is marginal. A TS28 behind it once failed
  to enumerate after a fast USB cycle (-71, "can't set config", 12/10); it
  had passed 14 boots there and every cycle on a direct port. So `arb
  torture` leaves out the USB cycles (`usb`, bt-disturb's) for a player
  whose port is the meter's, and the report says so. The way-back waits
  give a stuck device one reset plus set-config (usbport.Deadline).
  The meter then sat on a hub port; a sagging hub supply could explain it
  as well as the passthrough, so on 12/11 it moved to a PC port of its own.
  If players behind it there show no -71 over some days, the exclusion can
  go.
- A charge-stop watch is a `log` across the end of charge: the current
  should fall to the player's running draw and stay there.
