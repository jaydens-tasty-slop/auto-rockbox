# The dev loop with `arb`

Everyday use: build, run on the player, read what came back. The contract a
dev build keeps on the device is in [adding-a-target.md](adding-a-target.md).

## Setup

- `auto-rockbox` sits in (or next to) the port's checkout. The port's
  `auto-rockbox.toml`, found by walking up from the current directory, holds
  the bench's settings: build and toolchain paths, the webcam, Line In,
  card UUIDs, Bluetooth addresses, and each player's own keys
  (`[targets.NAME]`, listed in `arb NAME --help` and in the target class's
  docstring). Personal values go there, never in code.
- `uv sync` in auto-rockbox, then run `.venv/bin/arb` (or `uv run arb`)
  from the port's checkout.
- `arb targets` lists the players and their capabilities. A command
  appears for a player only when the player has what it needs (a dev shell,
  a framebuffer read, mass storage, ...).
- Start the bench services once per session if the checks need them:
  `arb webcam serve` (a frame a second) and `arb linein serve` (a second of
  Line In at a time). They publish into rings that every run and analysis
  reads.
- When a person aims the camera, give them `arb webcam aim --open`: the
  publisher's frame every second, upright, with a Rotate button and every
  camera control (focus, exposure, white balance, ...) as a slider with
  −/+ steps, applied live. Save writes the set to [webcam] for the
  publisher's next start; Reset goes back to it.

## One run

```
arb TARGET run build/TARGET/rockbox.elf 60 --keys "9000 D D S" --shots build/shots
```

1. The charger guard reads the battery and stops charging at the
   configured limit. Every device command does this.
2. The image goes onto the player (only the changed sectors are written) with
   a run config: the return time, the key script and any `--set KEY=VALUE`
   settings the dev build reads. A key the image never reads, or a value
   the dev shell does not take, is refused before any device call
   (`Target.check_settings`): the dev config can hold Bluetooth off
   (`bluetooth=off`) or leave the card's setting (`bluetooth=card`), never
   turn it on. Torture's `--set bluetooth=on` does it with a .cfg at each
   boot, which no step undoes, unlike `--after-boot "bt stack on"`, which
   the next .cfg a step loads turns off again.
3. The player boots, runs the keys, and after SECONDS returns to its
   flashing mode by itself, with its log in RAM that the return keeps.
4. `arb` prints the log. With `--shots`, webcam frames from the run, the
   framebuffer and a contact sheet of both are saved in the directory.

Exit status 3 means the player did not come back in time: a hang, a crash
before the log, or a power-off. Read `arb TARGET log` (and on the YP3
`arb yp3 fault` and `arb yp3 threads`) before running anything else,
because the next run overwrites them.

Key scripts: `arb TARGET keys "SCRIPT"` checks a script and says how long it
takes. Numbers wait that many ms, letters press keys, and `+` holds (see
`auto_rockbox/keys.py` and the target's letters).

With `--usb`, the dev build starts USB and its dev shell where the player
has one: `arb TARGET sh CMD` sends one command. On the YP3,
`arb yp3 run IMAGE 0 --usb` keeps it up (no return), and `arb yp3 shot`
takes a screenshot over the shell. A sleeping LCD shows its last frame, so
send a key first.

A boot with no return has one way back without a hand: the shell's `rom`
(`arb TARGET sh rom`) puts the player in its loader again. So check the
shell answers (`arb TARGET sh uptime`) before a `run IMAGE 0`; a player
whose tty the host can't open yet (no udev rule) gets a long finite return
instead, or it waits for someone to reset it. A build with
`HAVE_REBOOT_RECOVERY` also comes back on `arb TARGET recovery`, a USB
request it answers in disk mode too (unmount the card first); on the YP3
the reset clears the dev log. A build that parks on a watchdog reset
instead of returning (a release-path test build) treats the shell's `rom`
as a hang and parks dark: use `recovery` for it.

A player linked to the host's Bluetooth adapter drops its radio without
a disconnect when it resets into its loader, and the host holds the dead
link until supervision times out: once that stalled the adapter (no scan
enable) for 18 minutes. Unlink it first (`bluetoothctl disconnect ADDR`,
or the player's `bt stack off`), then send it to the loader. arb does
this itself for a target with `bt_address` set: `sh rom`, `sh !rom`,
`recovery`, the YP3's way to its ROM, a torture's returns (a step's
planned one, `!rom`, and at once after a lost reply, a hang or crash),
and the end of every `run` and `card-run`, where a dev build that went
back by its return time left its link dead (Target.run_done).

## Reading results

- **The log** first. Fault and panic lines, `LOST` (no return) and an early
  return are all failures. Check the lines you expected, too.
- **The camera against the framebuffer.** Panel faults (init, timing,
  washed out) never show in the framebuffer. Compare the contact sheet's two
  columns.
- **Line In**: `arb linein analyse 30` gives the level and tone per second
  for the last 30 s, and `arb linein gaps` gives the dropouts. Capture
  stamps run about 3 s behind the player, so shift the window when you line
  up events. Keep the PC's Line In at unity gain. `analyse --thd` adds
  each channel's harmonic distortion: step the output level against the
  tone's amplitude to find where the output stage clips (the purity column
  rounds to 100% long before). With USB in, into the PC's grounded input,
  a player can clip several dB earlier than on battery into headphones.
- **The card**: `arb TARGET card-run 'ls -R "$MP"'`, `card-push rockbox.zip`
  and `card-check` boot the build as USB mass storage, mount the card and
  run the command, then the player returns. It returns at `--seconds`
  whatever the command is doing, so size the window for the job: over
  full-speed USB a copy of small files runs at about 8 files a second
  (23,537 files took 51 minutes on a YP3-S), and fsck.fat on a full 64 GB
  card takes minutes. A command the return cut off shows I/O errors and
  leaves a dirty FAT; that is the window, not the card. The check is `fsck.fat` with
  its report, and `card-check --repair` fixes what it finds, once a udev
  rule tags the players' disks `uaccess` (vendor 1209, test product IDs;
  card.py). Without that rule there's only udisks' yes or no, so install it
  on a new bench before the first card write. Stock firmware leaves
  its own errors (duplicate entries, say): repair a card once before
  counting errors as Rockbox's. A build with exact module IDs
  (HAVE_EXACT_MODULE_API: a checksum of plugin.h) loads only its own
  codecs and plugins: after an image whose settings or plugin API changed,
  music stops ("codec api ... core wants ..." in the log) until that
  build's zip is pushed, so push it with the image. The checksum is of
  plugin.h preprocessed for the target (`-P`: no line markers, so lines
  in a false `#if` leave nothing), and even a moved declaration changes it.
  When a header edit is only for another build (the simulator), add it as
  an `#elif` or a block the target skips, compare `module_build_id.lds`
  with the last build's, and keep the card's modules.

## Habits

- Before each hardware step, write down what it tests and why.
- One process per device. The tools lock each player. Don't kill other
  tools by pattern to free a device: wait, or stop that process by its PID.
- Players of one chip family share their recovery mode's USB ID (every
  Actions boot ROM is 10d6:10d6, every SL6801 and SL6806 one 301a:2800).
  With two on the bench, pin each target's port (`[targets.NAME] usb_port`,
  the sysfs name such as "1-8"): an unpinned target refuses to pick one,
  and a tool that takes the first match talks to the wrong player. A pinned
  target talks only to its port (its ROM, dev shell and disk alike: one
  cable, one port), refuses another chip's ROM there, and locks the port
  (`usb-PORT`), so players on different ports run at once. With the port
  it holds its chip family's lock file shared (`/tmp/yp3dev.lock`,
  `ts17dev.lock`, `yp4dev.lock`): tools that take a whole family at once
  (rockslop's charger guard and flasher, yp3dev, ts17dev) flock it
  exclusively, so they skip or wait while any arb run holds a port of that
  family, and a run waits for them, except for a process above it that
  holds the file (a wrapper's `flock /tmp/yp3dev.lock arb ...`, or arb
  running a tool from `card-run`): that one holds it for the run. A run
  holds it through its return wait too, though it isn't talking to the
  player then, so long-return runs keep those tools off every player of
  the family until they come back. For a window for one of them, boot
  the others with no return (`run ELF 0 --usb`), or wait out their
  returns. `arb ports` lists every USB device by port, what it is and who is pinned there: the
  map to write after moving cables. The FNB58 is a passthrough: with
  `[fnb58] port` set, `arb fnb58 log --player NAME` moves NAME's port to
  the meter's while the log runs. Don't move the meter or a cable under a
  running tool: its lock is the old port's.
- Cards move between players and the card reader, so name them by what is
  written on them: `[ports]` labels the sockets (`"5-3.4" = "H1"`) and
  `[cards]` the cards by filesystem UUID (`"4A21-0000" = { label = "M7",
  player = "m7", note = "stock, exFAT" }`; player and note optional).
  `arb ports` then shows `[card M7]` on whichever reader or player holds
  it and `(unknown card)` on a disk neither `[cards]` nor a `card_uuid`
  names; `arb cards` lists the cards and where each is now, then the
  unknown disks: put a new card in the reader to read its UUID. Both point
  out a `card_uuid` two targets pin, or one `[cards]` gives another player.
- This PC's one Bluetooth adapter is leased the same way (`bt-radio`): one
  torture run or bt-peer command at a time may lend it to Bumble, and a
  lend waits for no other run's links (testing.md, Bluetooth peers).
- A marginal path (the FNB58 passthrough at high speed) can leave a device
  the kernel gave up configuring (error -71): listed, but no interfaces and
  no tty, so `arb ports` marks it "unconfigured". A pinned player's
  way-back waits (the ROM or download mode after a run, the dev shell after
  a boot or `usbcycle`, the card) give such a device one USB reset and its
  configuration before they give up, and say so on stderr.
- Never stop a tool while it talks to a boot ROM (flashing, card-run's
  boot, `rom`). A loop of runs stops between rounds (a stop file it
  checks), never by killing it. An SL6801 ROM whose transfer was cut
  mid-call kept enumerating as 301a:2800 but timed out on every call
  (`usb_send failed : LIBUSB_ERROR_TIMEOUT`). A USB reset and `arb yp3
  rom` did not bring it back; it needed the player's manual recovery
  (2026-12-16). Since then arb holds SIGINT, SIGTERM and SIGHUP over each
  call to a boot ROM and each whole flash write, smtlink_dump included,
  and acts on them after (stderr says one waits). SIGKILL cannot wait,
  nor a stop that ends in one, so the stop file is still the way out.
- Never leave a player charging unattended in its flashing mode. The guard
  stops the charger after each run, but a player left in the boot ROM for
  hours is not guarded.
- Build variants into a new directory. A long run reflashes its image on
  every recovery, so rebuilding over it changes what the run tests.
- Don't edit a tree while a build of it runs: the image mixes both. After
  changing a feature define, build into a fresh directory too. genlang
  renumbers the language IDs by feature, and an incremental parallel
  build keeps the objects it compiled before the renumbering. Those pass
  stale IDs: a simulator crashed in `talk_idarray()` reading past an
  array whose end marker was the old ID. To reuse a simulator's
  directory, delete its `apps/` objects older than `lang_enum.h` and make
  again.
- Every crash or open experiment goes into the player's backlog
  (`docs/PLAYER/TODO.md`) at once.
- A check worth running twice is a test: a scenario in `suites/` (or the
  player's module when only it has the hardware), not a script
  ([testing.md](testing.md), Writing scenarios). `arb TARGET test` after
  a change, before a long run.

## Adding commands

Player-only commands live in `targets/NAME/commands.py`. Workspace-only
commands go in a Python file named in the port's
`[plugins] modules`. Both use the same decorators:

```python
from auto_rockbox.registry import arg, command, group

@command("dump-otp", target={"ts17"}, help="read the OTP words",
         args=[arg("out", type=Path)])
def dump_otp(ctx, args): ...

group("nor", help="the NOR flash")
@command("nor dump", target={"ts17"}, help="NOR to a file", args=[...])
def nor_dump(ctx, args): ...
```

Raise an `auto_rockbox.errors.ArbError` subclass for a failure that the
user should see as one line. `ARB_TRACEBACK=1` shows the traceback.
