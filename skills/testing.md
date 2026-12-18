# Tests, soak and torture runs

Every check of a player is a **scenario**: one question with a check that
answers it, registered for every player that has what it needs. The same
scenarios run three ways:

- `arb TARGET test`: each once, in bring-up order, with a verdict. Run it
  after a change, while bringing up a driver, and on a release candidate.
- `arb TARGET soak` and `arb TARGET torture`: at random by weight for hours.
  A driver works only once it has run for hours while other things happen
  around it, and long runs find what a pass misses.

Both long runs record every step and keep going after a failure so that one
bug doesn't hide the next.

## Test passes

```
arb yp3 test build/test-elf/rockbox.elf build/test/RUN                 # everything
arb yp3 test build/test-elf/rockbox.elf build/test/RUN storage audio   # some areas
```

The soak scenarios come first (no dev shell needed), then the torture
scenarios over the dev shell. Each step passes, fails, or **skips** when it
had nothing to test (no music library on the card, no Line In capture).
`OUT/summary.md` lists every step, then the scenarios left out and what
they need: during bring-up, that list is what is left to do.

- **Areas** follow bring-up's driver order, then what builds on the
  drivers: boot, lcd, keys, storage, audio, power, usb, rtc, record, fm, bt,
  playback, ui, plugins, db (`engine.AREAS`).
- A pass uses seed 1 unless `--seed` says otherwise, so two builds make the
  same choices. `--only a,b` runs named scenarios (also those off by
  default), `--repeat N` runs N steps of each.
- One step samples one choice (one codec file, one plugin). A pass catches
  what breaks outright; torture's hours catch the rest. Every plugin once:
  `torture --only pluginsweep --until HH:MM` (the sweep walks the list in
  order; about a minute a plugin on a Lark player).
- `--only codectest` plays every /codectest file in one step (~15 s each), a
  line per file: its decode hash or what went wrong. The player's known
  limits (`slow_codecs`) are reported, not failed ("now plays" once they do).
- All of the YP3's torture scenarios once take about 20 minutes.

## Long runs

| | `arb TARGET soak` | `arb TARGET torture` |
|---|---|---|
| A step is | a whole boot with a key script | one action over the dev shell |
| Needs | the dev loop only | a dev shell over USB serial |
| Finds | boot, cold start, key, power and panel faults; real-key UI paths | races and leaks under load: playback with everything else, codec and plugin churn, FM, recording, USB, Bluetooth |
| Judged by | the log after each return, Line In, the contact sheet | health counters after every step, the log after each crash |

A new player gets the soak first, because it needs no shell. Torture comes
once the dev shell works. A release needs both
([release.md](release.md): 50 h of torture and 8 h of soak).

## Running

```
arb ts17 soak build/ts17/rockbox.elf build/soak-RUN --hours 8 --shots --set volume=-15
arb yp3 torture build/yp3/rockbox.elf build/torture-RUN --until 07:00 --seed 3
```

- Build the image into its **own directory** and leave it alone during the
  run. Recovery reflashes that file, so rebuilding over it changes what the
  run tests.
- A start-up change (flash mode, clocks, board detection) gets a
  boot-cycle soak: the boot kinds only (`--only boot,crash,failsafe,recovery,usb-hash`)
  with `--expect REGEX` for the line the change logs at every start, e.g.
  `--expect '^nor: 85 60 15 -> quad 54\.9 MHz$'`. Each boot in a step's
  log must have it (boots counted by `Target.boot_line`), so a fallback
  after a reset fails the step.
- A storage driver's error path gets `sd-recovery` (`--only sd-recovery`):
  the dev build exports a word `dev_sd_fault` (bits 7:0 transfers to fail,
  given up under way; bit 8 reads on a 1-bit host bus; bit 9 writes only),
  and the step pokes it before an sdtest. Errors the controller never
  raises on a good card are found only this way.
- **Card media comes from arb.** `arb media-tone DIR` writes the test tone
  (the `[media] tone` WAV every set is encoded from, and the MP3 the soak
  and dev runs play). Torture plays `/codectest` (one clip per codec, from
  `arb media-codectest OUT`) and the stress set
  (`arb media-stress OUT --source OUT/codectest/flac_16_44.flac`: `/stress`
  plus its playlist). Copy OUT's contents to the card root once, for
  example with `card-run 'cp -r OUT/. "$MP/"'`, plus `arb media`'s video/
  as /video and tone.mp3 into the player's dev folder. Library scenarios
  skip when the card has no music library.
- **The scale set** (`arb media-scale OUT`: /scale, ~9,500 tiny tagged
  tracks in ~1,000 folders, and folders of 255 to 2000 entries) tests
  what a small-RAM player does with a big card. `--only scale` (database
  rebuild: every track, or "Database full: N of M tracks", and clean
  after), `rfascale` (Random Folder Advance's scan, Edit, Play Shuffled)
  and `bigdir` ("Dir Buffer is Full!" only past the folder limit). They
  are off by default, and a rebuild takes minutes. The set's database
  replaces the card's own, so rebuild after removing /scale.
- **A database commit change** gets `arb db-check DB --temp TMP [--same
  DB2]`. It checks every entry's strings against the scan's
  database_tmp.tcd (copy it before the commit takes it), each sorted tag
  file's order, and the unique tags once each; with --same it requires
  byte-identical files. In the simulator (with AddressSanitizer), boot
  with a scan's temp file in simdisk/.rockbox and no database, then check.
  For the YP3's card sort, commit the same temp file twice: once in RAM
  (a set that fits), once on the card (a build with
  -DTAGCACHE_EXT_TEST=8192). The two must be --same.
- Start `arb linein serve` (and `arb webcam serve` for `--shots`) first.
  Keep Line In at unity gain, and check what is on the card before blaming
  the player (some test files step down 12 dB at 10 s by design).
- **Pin the volume** with `--set volume=DB` (every boot sets it). Random
  keys in a browse step can open the WPS, where Up and Down change the
  volume. The setting persists, so later steps play quieter until quiet
  test clips sink into Line In's noise floor.
- **Keep Bluetooth off** for wired checks. A player with Bluetooth on
  auto-connects at boot to the last device it paired with. If that device
  is this PC, the test audio goes to the PC's speakers or headphones
  instead of Line In. The TS17 soak boots with `bluetooth=off` unless
  `--set bluetooth=card` says otherwise (`Target.soak_settings`). Torture
  keeps the player's stream on a null sink when the player's `bt_address`
  is configured (its bt-* scenarios need it), and the TS17's torture boots
  with Bluetooth off when it is not.
- `--only a,b` and `--weights a=5,b=0` focus a run on one area, for
  example to check a fix. `--seed` repeats a sequence.
- Watch the run log for `FAIL`, `LOST` and tracebacks. Don't poll it.
- **Stop a run** by creating `STOP` in its run directory: it ends before
  the next step (removing the file), never mid-step, so never in a
  recovery's flash. Killing the process can land in that flash. A run
  started again goes into a new directory: step and crash files are
  numbered per run.
- Don't leave a run charging unattended past the charge guard's limit.

## Reading a run

The run directory holds `steps.jsonl` (one line per step: scenario, time,
pass or fail, problems, note), `NNN-name.txt` with each step's output, and
`NNN-name.png` contact sheets (framebuffer beside webcam frames).

For each failure:

1. **Check the signal before the checker.** Look at the raw Line In
   seconds, the frames and the log lines that the checker judged. Each of
   these was once a checker bug rather than a player bug:
   - two capture seconds published within one wall second;
   - a music clip judged as a tone with dropouts;
   - the capture running about 3 s behind the player;
   - a test file that steps down by design.
2. **Find the first bad thing**, not the loudest. A hang shows up as a
   watchdog return. The thread snapshot and the tick trace (`arb yp3
   threads`, the log's last PCs) say where it spun. A last PC that moves
   from run to run, and a tick that stopped, mean a fault the image did not
   log: get the fault handler in first (adding-a-target.md, Faults), not
   more guesses.
3. **Reproduce it narrowly**: `--only` that scenario, then a plain `run`
   with the same keys or shell commands.
4. **Put it in the player's backlog at once** (`docs/PLAYER/TODO.md`): the run, the step, what was seen, and
   the first guess. Do this before fixing it.
5. Verify a fix with a targeted run, then let the next full run confirm it.

## Writing scenarios

A scenario is a function registered for a suite and an area. It gets a
`StepContext` (the target, the run's random generator, the step's output
path) and returns an `Outcome` (problems, a note, the output text):

```python
from auto_rockbox.engine import Outcome, StepContext, scenario
from auto_rockbox.suites.soak import boot

@scenario("sdtest", suite="soak", area="storage", weight=2)
def sdtest(step: StepContext) -> Outcome:
    out = boot(step, 90, settings={"sdtest": "512 16 odd"}).outcome
    if "errors 0" not in out.output:
        out.problems.append("SD read-back errors")
    return out
```

- **A check is a scenario, not a script.** A probe or one-off script that
  checks something (a driver just brought up, a fix) becomes a scenario in
  its area, so it runs again on the next change, in every pass and every
  long run, and on the next player.
- **Generic first.** Write it for every player: the Target API, the dev
  shell's shared commands (`apps/dev_shell.c`) or the run settings every
  dev build takes, with what differs (a path, a limit, a station) in the
  Target or the workspace config. A case found on one player is a case for
  all. Only a scenario that needs hardware or shell commands no other
  player has goes in `targets/NAME/`.
- **One question per scenario**, with a check that answers it: an expected
  log line, a tone on Line In, a frame on camera, a counter that must not
  move.
- **Randomise what the user could vary**: files, timing between keys,
  volume, the order of actions. Record the choices in the step's output
  so that a failure can be replayed.
- **No false positives.** A checker that cries wolf gets ignored. When a
  check fails on a good player, fix the check first, and add a test with
  the sample that fooled it.
- **Earlier steps leave state** (torture): music still playing, a plugin
  open, a setting changed. Set up what the check depends on. A theme
  setting (the status bar, colours, a font) applied while music plays
  stops it by design (`settings_apply_skins()`, as upstream), and the
  menus redraw for the stop: `lcdfill` stops playback before its .cfg
  (TS28 long1: two fills "covered" by a stop the step itself caused).
- **Skip when there is nothing to test**: `return t.skip(why)` in torture,
  `Outcome(note="skipped: why", skipped=True)` in soak. A skip that passed
  silently would hide a card without its test files.
- **Health between steps** (torture): faults and panics in the log, PCM
  underruns, UI stalls over 1 s, and free memory that keeps falling
  (free plus the playback buffer while playback holds it, `abuf`: a port
  that keeps the buffer after a stop has nearly all free memory in it).
  Each counter has a budget. Going over it is a failure even when the step
  itself passed.

Every player's soak scenarios (`suites/soak.py`: boot, crash, poweroff,
sdtest, fsck, usb-hash, udelay, backlight, keys, tone, flick, fm-station, fm-scan, fm-record, mic-record, games) use only the run settings every dev build takes
(`dev_boot`: `sdtest=`, `crash=`, `poweroff=`, `play=`, `sh=`, ...) and the
Target API, so they run on a player whose dev shell doesn't work yet. A
player's own (`targets/NAME/soak.py`) follow its menus, and one of the same
name replaces the generic one.

`backlight` also tests the panel's wake: the backlight goes off, the panel
sleeps, and the first level wakes it with nothing else drawing (the shell
runs the test on the UI thread, theme off). A UI that redraws after every
wake hides a panel that only starts on a later write: the TS28's stayed
dark at levels 1 and 2 (no TE in its log, "brightness 1 hardly lit") until
its first write moved to 120 ms after display-on. Its levels have to be
white on camera; the menu at level 1 means the UI drew over the test.

A sweep judged by brightness on camera needs the camera's exposure fixed
(`[webcam] backlight_exposure`, held for the step): by daylight its auto
exposure saturated the panel's white and read the room's glare off the dark
panel as brighter than the lowest level. Pick the value with the sweep
itself, full well under 255 and each level above the last. A run's frames
are named by when the publisher wrote them: on a loaded host its encoder
(nice 19) fell ~10 s behind, and frames named by when they were copied
showed the step before.

A touch player's list feel is a scenario, not a look at the panel: `flick`
scrolls a 60-row folder (it makes `/flick` on the card) with key-script
drags and judges the build's `fling`, `coast` and `spring` log lines: every
drag a fling, taps on a moving list caught, nothing opened, a slow pull at
the top drawn past it and sprung back within 1.5 s, coasts and springs at
30 fps or more. Its note gives the farthest any end was drawn past. Work
out a list's motion in the simulator first: an LD_PRELOAD that wraps
SDL_WaitEvent can feed it timed drags and save every presented frame, and
the rows' positions measured off those frames show the curve (don't
eyeball it). Then on the player. Two simulator traps: its settings save
through a `.new` file that the next boot renames into place, so a run
that quits right after a change hands it to the next (a theme, a start
screen that resumes playback): reset `.rockbox/config.cfg` and remove the
`.new`, `.old` and `.resume.cfg*` files before each scripted run. And
with touch on it reads the arrow keys as the 3x3 grid's (key_to_touch),
so feed a player's own keys by the others its button map gives them.
Keep a touch test's points off the list's edges and off a mini player
(the bottom fifth while music plays): a drag that starts there isn't the
list's, and a tap there is the theme's.

A panel's refresh is a UX setting to measure, not to max out. A frame
that no longer fits a refresh waits for the next, so a faster panel can
halve the frame rate: the TS28 at 60 Hz coasted at 30 fps (its list
frames take 17-22 ms), at 49 Hz at 49. After a refresh change, run `flick`
quiet and with music, and read the `transition` lines' "late" counts.

The games a build must ship are the Target's `games`: each plugin with a
key script that starts a game from its menu, plays it and quits with the
player's keys. `games` runs one per step, in turn (`--only games` covers
them all in as many steps), from `sh=run` at boot, and fails a game that
never started or that the keys could not leave (no `rc 0`): a keymap bug.

A step that raises an error comes back at once, so the same error three
steps running ends the run rather than spinning until its deadline (a
stale webcam once wrote 880,000 empty steps); `--shots` checks the webcam
publisher before the first step.

### Torture suites

Every player's dev build has the same shell (`apps/dev_shell.c`), so the
torture scenarios are shared: `suites/rockbox_torture.py` holds them and
`RockboxTorture`, the suite they run in. Each player has a subclass in
`targets/NAME/torture.py`, registered with `@player_suite("NAME")`, that
declares what differs:

- The card's dev folder is the Target's `dev_dir` (the build's
  `DEV_CARD_DIR`): the settings files the steps load and the tone live
  there. By default the suite writes the settings files once per run over
  USB mass storage; the YP3 pushes them with every boot instead.
- `key_map`: the scenarios press the YP3 pad's keys (U D L R S, UL Home,
  held S the context menu); a player with other keys maps them to its own
  by meaning, from its keymap (the TS28: the volume keys move in lists,
  Back held goes home, M opens the context menu). Waits and touches pass
  through.
- `main_menu`, `slow_codecs`, `expected_msgs` (errors a scenario provokes
  on purpose, such as the YP3's heap limits), `charge_limit`, and
  `boot_settings()` (the TS17 boots with `bluetooth=off` unless its
  `bt_address` is configured). A `main_menu` without Recording or FM
  Radio (the SL6806 builds') leaves out `record`, `recui` and `fmui`.
- `features`, what the build has that some scenarios need (`needs=`):
  `lcd-gate`, `fm-tune`, `amp` (the speaker's amplifier enable reads
  back: the amp scenario, the speaker on at a muted volume, wants it on
  only while something plays), `alarm-wake` (the wake-up alarm wakes the
  build from a real power-off with USB in: the wake scenario, which then
  needs `cold_return_s()`, an image that returns by itself after a cold
  boot), `fm-monitor` (the shell's `fmmon` gives the FM capture's
  periods, overruns and dry spells: fm-hour), `bt-hid` (a build with
  Bluetooth game controllers and keyboards).
  A player without one simply does not run those scenarios. What every
  scenario relies on comes with the shared dev layer: Home selects the main
  menu's first item, and `dryoff` turns a menu power-off into a return to
  the host. The bt-* scenarios need `[targets.NAME] bt_address`.
- Hooks for the player's own shell commands and records: `prepare()`,
  `gate_on()`, `fm_tune()`, `amp_on()`, `cold_return_s()`,
  `bt_fail_details()`, and the crash records (`records()`, `wait_host()`,
  `expected_return()`).

Shared torture tests that need set-up on this PC:

- `linein` and `volume` need `arb linein serve`, the tone in the dev
  folder, and the output wired to Line In at unity gain. `linein` also
  counts sample slips (clicks) in the tone's loud part; `volume` plays it
  at two volumes and checks the level moves by the step.
- `dac` plays the audio test signal at the volume of a saved analysis of
  the same player on the same bench, and holds the new analysis against
  it (gain, response, THD+N, noise, crosstalk, polarity). It is skipped
  without `[targets.NAME.dac]`: `signal` (card path), `timeline`,
  `baseline` (a `result.json` of `arb audio analyze`), `volume`.
- `hang` spins the shell's thread; the recovery watchdog must bring the
  player back by itself (`expect_return` makes that return no failure).
- `usbconfig` changes a setting's line in the card's /.rockbox/config.cfg
  (and its .new) over USB mass storage while the build runs, and reads the
  setting back once the session ends: no reboot (HAVE_USB_SETTINGS_RELOAD;
  a build without `settings_usb_disconnected` skips it). The session is the
  shell's `usbstorage`: mass storage through the USB screen, as a cable
  plugged in in that mode, with the serial shell beside the disk; only an
  unplug ends the USB screen (a host's eject does not), so it ends with a
  simulated one. The card is mounted by `card_uuid` through udisks, as for
  the card check. It needs `usb-cycle`: left out on the FNB58.

A torture run ends with the card's filesystem check over USB mass storage
(`--no-fsck` leaves it out); its verdict goes into report.md.

A scenario that needs commands only one player's shell has (the YP3's `fm`,
`fmregs`, `fmmon`) registers in that player's module with `target={"NAME"}`.
New shared scenarios go in `suites/rockbox_torture.py` (`rockbox_scenario`,
with its area), gated by a feature when a player may lack what they need.

## Bluetooth peers

`arb bt-peer` gives a port's own Bluetooth stack something to talk to
(Bumble: `uv sync --extra bt`):

- **`sink`** and **`hid`** run against the simulator. Bumble serves it a
  virtual controller as H4 over TCP and plays an A2DP sink with AVRCP
  controller, or a DualShock 4 or keyboard. `hid --sim DIR` starts the
  simulator itself. Build it from the branch under test: a stale build
  maps the pad keys differently. Its `simdisk/.rockbox/bluetooth.dat` keeps
  pairings between runs, so clear it when another peer paired last.
- **`sinkhid`** is multipoint: the sink and a pad connected at once
  (three controllers on one virtual link). It starts the simulator, which
  connects both; the pad presses keys beside the stream, is dropped and
  comes back (`--pad-pages`: it pages the stack, for a build that keeps
  page scan on while linked). A lost pad is not paged beside the sink
  (paging costs the stream gaps) but is when alone; a lost sink is paged
  again while the pad stays up.
- **`oppsend`** is a phone sending files (OBEX object push) to the
  simulator, which it starts discoverable; its test hook answers each
  offer (`--answer`; `--press-once S`: one press only; `none`: no key may
  be pressed), on a dark screen with `--backlight S`, cancels a file half
  way (`--cancel-at`) or shuts down (`--shutdown-at`); the phone may abort
  one (`--abort-at`) or break
  the first off with a new Connect (`--reconnect-at`). What reaches
  `simdisk/Downloads` must hash the same under the name the apps give it,
  nothing may be left of the rest, and the apps must see each saved file
  done; the run deletes what it put there. `--sink` streams first: taking
  a file stops playback, so the stream must stop then. `--acl-rate`
  paces the phone's controller (0: unpaced); the round trips are the
  host's, so the throughput is the stack's ceiling, not the radio's.
  For integrity, `--rx-frag 512` gives the stack its ACL as the YP3's
  driver does (512 and the rest), `--rx-fuzz SEED` cuts at random points
  too, and `--squeeze N` shrinks the transfer buffer (its ring wraps
  more). `--pattern` makes the `--make` files a counter (each 32-bit
  word its offset; also on a player): a damaged copy is reported as runs
  of wrong bytes with the offset they came from (`-666`: the RFCOMM
  frame before). `--sniff SLOTS`: the phone asks for sniff mode before
  each file, between an accepted file's packets and after the last; the
  stack must take the link out of sniff when it takes a file and refuse
  sniff until the file ends (the model has the modes, not sniff's timing).
  `--auto-accept` turns on the receiver setting (files from paired
  senders taken unasked) and `--relink` puts each file on a link of its
  own: with `--forget` the first pairs on its link and must still be
  answered with a key, the rest come from a paired sender and must take
  none. `arb yp3 bt-peer oppsend` sends to a real player through BlueZ's RFCOMM
  socket instead (from libc: uv's Python has no AF_BLUETOOTH; paired,
  Bluetooth on), each offer answered with a key on its shell (a press
  under way ends before the next offer; `--answer none`: none); KiB/s
  and SHA-256 per file, `--read-back` checks them over USB storage (which
  boots the configured dev build). Dev builds log a line per file saying
  where its time went (`bt: obex file N: ... ms; ... packets`), and each
  shell key script as it starts (`keys: S (shell)`).
- **`oppreceive`** is the other way round: the simulator sends files
  (as "Send via Bluetooth" does once a device is picked, `send=ADDR>PATH`)
  to a virtual computer with an Object Push record and OBEX server. The
  `--make` files go into `simdisk/arb-oppreceive` (`--folder`: the folder
  is sent, its files flat). The computer answers `--answer yes|no`,
  refuses a file part way with `--refuse-at N`, takes packets up to
  `--max-packet`, may give a `--connection-id`, and loses the link with
  `--drop-at N`; `--cancel-at N` cancels on the player's progress screen.
  What the computer kept must be byte-identical, and each file's result in
  the simulator's `bt-test: push` lines must match (ok; declined;
  cancelled, with an Abort; failed; lost or failed). No request
  may exceed the computer's largest packet. The computer keeps its files
  in OUT/received. With `--receiver-sim DIR` a second simulator receives
  instead, player to player: DIR is a build directory of its own
  (`rockboxui` and `simdisk/` copied from `--sim`'s will do, again after
  each rebuild), its HCI on the next port. It answers `--answer` with its
  own `files=`, `--drop-at N` powers it off N bytes into a file, and what
  it saved in its `simdisk/Downloads` must be byte-identical. Give
  `--forget` so the two pair afresh.
- **`pcreceive`** is this PC taking files through BlueZ with no obexd:
  the system's Python (dbus-python) registers an Object Push profile on
  `--channel` (BlueZ adds the SDP record; no pairing or authorization
  asked) and hands each connection's socket to arb's OBEX server, which
  takes, refuses (`--answer no`) or refuses part way (`--refuse-at`).
  Files go to OUT/received with a line each (size, ms, KiB/s, SHA-256).
  The profile goes when the run ends, Ctrl-C and errors too. `arb yp3
  bt-peer oppreceive` is its scenario: the files go on the card over USB
  mass storage, the dev build boots with its shell, and the player sends
  each case with `bt stack send ADDR PATH` (the apps' own send minus the
  device picker; `bt stack push` says how it went): one file, 5 MB, a
  folder (each must hash as on the card), a decline, a refusal part way
  (the player says failed) and a cancel (Left on the player once `--at`
  bytes came: an Abort). The player must be paired with this PC.
- **`pcsink`** and **`pcheadset`** use this PC's adapter against the
  player: the PC as an A2DP sink, or as a headset paging the player cycle
  after cycle. `arb yp3 bt-peer hid` is the HID device over the air.
- A PC has one adapter, and lending it to Bumble (`pcheadset`, `yp3
  bt-peer hid`, torture's bt-headset and bt-hid) cuts every link BlueZ has
  on it, other runs' too. Two locks let several tortures share it. The
  `bt-radio` lease is the right to lend it: a torture with `[bluetooth]
  adapter` tries it once as it starts and keeps it for the run; a run
  without it leaves bt-headset and bt-hid out ("Bumble steps left out:
  this PC's adapter is leased to PLAYER" in report.md). The `bt-radio-use`
  lock is held shared by every run with bt-* scenarios, and exclusive for
  a lend, taken without waiting: while another run's links use the
  adapter, a Bumble step skips. A run whose start finds the adapter lent
  waits up to 20 min, then skips its bt-* steps. The commands take both
  without waiting and refuse while a torture holds either.
- Each run writes its btsnoop, keys and log to its output directory. When
  a result differs from what you expect, diff two runs' HCI traffic
  packet by packet before suspecting the peer. In this port, a sink
  failure turned out to be a race inside the stack: it streams silence
  until its mixer has PCM.
- This PC's adapter can fail too. After one bt-headset step, its links
  came up and paired but carried none of the player's data (SDP and
  AVDTP unanswered; the peer's btsnoop showed nothing received). Neither
  HCI_Reset (BlueZ power off and on, Bumble's start) nor a reboot of the
  player cleared it; `usbreset VID:PID` did. Torture's Bluetooth setup
  now USB-resets the adapter once before it fails, and notes it when that
  was the fix.
