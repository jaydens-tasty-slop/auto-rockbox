"""The torture of a Rockbox dev build through the dev shell every player's
build shares (apps/dev_shell.c): its commands and replies, the health line's
Rockbox fields, what every step is checked for, and the scenarios every
player runs (suites/torture.py runs them). A player's subclass of
RockboxTorture (`@player_suite("NAME")`, targets/NAME/torture.py) says where
its dev folder is and adds what only its own shell or hardware has.

    arb yp3 torture build/torture-elf/rockbox.elf build/torture/RUN --hours 6

The card is set up as for the dev loop (the port's docs/testing.md, Card
setup): /codectest/ test files (`arb media-codectest`), /stress/ and
"/Playlists/Stress test.m3u8" (`arb media-stress`), /.rockbox/rocks/ plugins
and the codecs built with the core, a music library (artist/album folders;
library scenarios skip without one), a built database, the cabbiev2 theme,
/video/ videos (`arb media`'s video/), and tone.mp3 in the player's dev
folder (`card_dir`, the target's dev_dir; `arb media-tone`: 1 kHz left,
1.5 kHz right, 12 dB down after 10 s). The settings files the steps load
(cfgs()) go into the dev folder before the run's first boot, the lcdfill skin
into the skin folder (card_files()), with the player as USB mass storage
(capability "storage"; put_card_files), unless the player puts them there at
every boot.

After every step: the messages it put on the screen (`msgs`: splashes, yes/no
prompts, plugin errors) fail it when they read as errors (ERROR_MSG, less the
scenario's `expected_msgs` and the plugins known to fail without their data);
a track played from its start must decode to the same hash as earlier plays
of that file over as many frames; a Video Player play must not underrun,
drop over VIDEO_DROP_MAX of its pictures or lose its second core; with a
charge limit, the charger must be off above it; a database build must end
before the next step.

What players differ in is declared by their subclass (the dev folder on the
card by the target, Target.dev_dir):

    main_menu      the main menu's items in order (root_menu.c); what it holds
                   is a feature: Recording "recording" (record, recui), FM
                   Radio "fm-radio" (fmui)
    slow_codecs    /codectest file name prefixes known too slow or over a limit:
                   the random steps leave them out, codectest reports them
    stress_limits  /stress file name prefixes the player cannot play at all (a
                   codec it does not build, one past its heap): the steps
                   leave them out, and shuffle and endseek play a copy of the
                   stress playlist without them (stress_playlist)
    expected_msgs  per scenario, the error messages it provokes on purpose
    charge_limit   % set at each boot (t_default.cfg; HAVE_CHARGE_LIMIT builds)
    features       what the build has that scenarios need (needs=):
                   lcd-gate      gate_on() reads the LCD controller's clock
                   fm-tune       fm_tune() tunes without the radio screen
                                 (FM recordings)
                   fm-monitor    `fmmon` counts the FM capture's periods
                                 (fm-hour)
                   amp           amp_on() reads the speaker amplifier's enable
                   alarm-wake    the alarm wakes a real power-off (wake)
                   bt-hid        Bluetooth game controllers and keyboards
                                 (HAVE_BLUETOOTH_HID)
                   power-lock    Power's tap locks the keys with the screen
                                 out, its next press unlocks and lights it
                                 (HAVE_KEYLOCK_SCREEN_OFF; health's locked
                                 and lit; powerlock)
                   touch-gestures  the edges' swipes go Home and Back and
                                 pull Now Playing down, drawn with Screen
                                 Transitions on (HAVE_UI_TRANSITIONS;
                                 homeswipe, backswipe, pullswipe,
                                 pullreturn)
    home_swipe     with touch-gestures: the key-script stroke that goes Home
    back_swipe     ...the one that goes Back
    pull_swipe     ...the one that pulls Now Playing down, in the panel's pixels
    wps_back_key   ...and the key that leaves Now Playing as Back does (Browse),
                   in the player's keys
    power_key      with power-lock: the Power key, in the player's keys

and hooks: boot_settings, put_card_files, prepare, gate_on, fm_tune,
bt_link_table, bt_fail_details, and TortureSuite's records, wait_host and
expected_return.

The bt-* scenarios make this PC the player's headset, through BlueZ, with
the player's stream on a null sink for the whole run (never the speakers).
They are in a run only with the player's address configured, and need it
paired with this PC (`arb bt-peer pcsink`) and a Bluetooth build:

    [targets.NAME]
    bt_address = "AA:BB:CC:DD:EE:FF"    # the player's BD_ADDR
    [bluetooth]
    sink = "arb_null"               # the null sink its stream goes to (made if missing)
    adapter = "usb:VID:PID"         # this PC's adapter for Bumble (bt-headset, bt-hid)
    btmon = "/usr/local/bin/btmon-bench"    # optional: a btmon with CAP_NET_RAW

With btmon set, each bt-* step records BlueZ's HCI traffic and keeps it as
NNN-bt-CASE-hci.btsnoop when the step failed (bt.hcitrace).

`bt-pcpower` (this PC's adapter off and on: it once wedged until bluetoothd
restarted) is off unless --weights gives it a weight. bt-headset and bt-hid
lend the adapter to a Bumble peer (`arb bt-peer pcheadset`, `arb yp3
bt-peer hid`; `uv sync --extra bt`) with keys of its own: both sides forget
theirs first, and the next step pairs the player with this PC again
through a bluetoothctl agent.

Several runs on one PC share its one adapter (btpeer.RADIO, RADIO_USE). A
run with [bluetooth] adapter that can draw bt-headset or bt-hid tries the
adapter's lease once before it starts, naming its player, and holds it for
the run; without it, bt-headset and
bt-hid are left out (report.md: "Bumble steps left out: this PC's adapter
is leased to PLAYER"). Every run with bt-* scenarios holds the use lock
shared for the run, waiting up to BT_USE_WAIT_S at the start while another
run's Bumble step has the adapter (without it this run's bt-* steps skip).
A lend takes the use lock exclusive without waiting: while another run's
links use the adapter, the Bumble step skips instead of cutting them.
"""

from __future__ import annotations

import calendar
import dataclasses
import functools
import io
import itertools
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from argparse import Namespace
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar

import numpy as np
from PIL import Image

from .. import card, engine, fb, fmcheck, linein, media, usbport, webcam
from ..audioq import analyze, signal
from ..audioq import slips as slip_finder
from ..audioq.audiofile import load_capture, write_wav
from ..audioq.dsp import arr
from ..bt import bluez, hcitrace
from ..btpeer import RADIO, RADIO_USE, analysis, have_bumble, pcsink
from ..btpeer.options import HeadsetOptions, HidOptions
from ..elf import Elf
from ..errors import ArbError
from ..lock import DeviceBusy, DeviceLock, SharedLock, lease, leased_to
from ..registry import Context, arg, command
from ..shot import missing_runs, parse_rows, screenshot
from ..target import Lcd, RunRequest, Target
from .soak import ALARM_WOKE, CAUGHT, COAST, FAILSAFE, FAILSAFE_ALARM_MIN, FLING, SPRING
from .torture import Health, Lost, Records, Register, TortureError, TortureSuite, scenario

# Suite features (Suite.features)
ROCKBOX = engine.suite_kind("rockbox")  # the suite is a RockboxTorture: every scenario needs it
LCD_GATE = "lcd-gate"           # gate_on() reads the LCD controller's clock gate
FM_TUNE = "fm-tune"             # fm_tune() tunes without the radio screen
FM_MONITOR = "fm-monitor"       # `fmmon` counts the FM capture's periods (fm_periods)
AMP = "amp"                     # amp_on() reads the speaker amplifier's enable
ALARM_WAKE = "alarm-wake"       # the RTC alarm wakes the build from a power-off on USB
BT_PC = "bt-pc"                 # this PC can be the player's headset
BT_BUMBLE = "bt-bumble"         # and its adapter can be lent to a Bumble peer
BT_HID = "bt-hid"               # the build takes Bluetooth input devices
HOME_ANYWHERE = "home-anywhere" # one Home from any screen a menu opens gives the main menu
TOUCH_GESTURES = "touch-gestures"   # the edges' swipes: home_swipe, back_swipe, pull_swipe
POWER_LOCK = "power-lock"       # Power's tap locks with the screen out: power_key
USB_CYCLE = "usb-cycle"         # usbcycle()'s unplug and replug: not through the FNB58
# What the build's main menu holds (main_menu), as features of every Rockbox
# torture: Recording only with HAVE_RECORDING (the shell's `rec` too), FM
# Radio only with a tuner (root_menu.c)
RECORDING = "recording"
FM_RADIO = "fm-radio"

# The card (the dev folder's files are the suite's: card_path())
CFGS = {
    "t_sleep.cfg": "backlight timeout: 3\nbacklight timeout plugged: 3\n"
                   "lcd sleep after backlight off: 2\n",
    "t_wake.cfg": "backlight timeout: 15\nbacklight timeout plugged: 15\n"
                  "lcd sleep after backlight off: 5\n",
    # rockgpt: lit while the bot thinks and answers (t_wake.cfg after)
    "t_lit.cfg": "backlight timeout: on\nbacklight timeout plugged: on\n",
    # lcdfill: the status bar's icons redraw over a fill within a second
    "t_nobar.cfg": "statusbar: off\n",
    # amp: the speaker on whatever the jack says, then back to the default
    # of a player with a speaker and headphone detection (AMP players)
    "t_spkon.cfg": "speaker mode: on\n",
    "t_spkauto.cfg": "speaker mode: auto\n",
    # English by name: the built-in one is "lang: " (no file), and a .cfg
    # with that keeps whatever language a crawl selected, so t_base.cfg's
    # restore left the menus in Chinese (TS17 torture 10). The main menu in
    # its default order (MAIN_MENU, menu() walks by index): random keys in
    # Settings > Main Menu reorder or hide items, and the card keeps that
    # (TS17 torture 29: Database went to Settings)
    "t_default.cfg": "wps: -\nsbs: -\nfms: -\niconset: -\nviewers iconset: -\n"
                     "backdrop: -\nforeground color: FFFFFF\nbackground color: 000000\n"
                     "selector type: bar (gradient)\nstatusbar: top\nui viewport: -\n"
                     "lang: /.rockbox/langs/english.lng\nroot menu order: -\n"
                     "speaker mode: auto\n",   # amp's "on" must not outlive a lost run
    # the same main menu again mid-run (main_menu_check)
    "t_menu.cfg": "root menu order: -\n",
}
# homeswipe, backswipe, pullswipe (TOUCH_GESTURES): Screen Transitions on,
# the swipes drawn (Home and Back along with the finger, Now Playing dropping
# in after the pull), or off, undrawn (settings_list.c "screen
# transitions"; `set` would save it unapplied)
GESTURE_CFGS = {"t_anim.cfg": "screen transitions: slide\n",
                "t_noanim.cfg": "screen transitions: off\n"}
# lcdfill: a status bar skin that draws nothing (t_nobar.cfg loads it). The
# built-in one still draws with the bar off on a panel with rounded corners
# (the list title in the band between them), over the fill at every refresh
# (YP4 torture 2026-12-16: 5 of 5). By its card path: Rockbox opens a skin
# setting's name in WPS_DIR only (skin_engine.c get_skin_filename), so one in
# the dev folder never loaded (YP4 night 12/16: 6 of 6 still)
WPS_DIR = "/.rockbox/wps"
FILL_SBS = {f"{WPS_DIR}/t_fill.sbs": "%Vi(-,0,0,-,-,1)\n"}
THEMES = ("/.rockbox/themes/cabbiev2.cfg", "/.rockbox/themes/rockbox_failsafe.cfg")
THEME_DIR = "/.rockbox/themes"
THEME_PLAY_S = 8                # themesweep: Now Playing this long before its screenshot
# themesweep: the heaviest codecs of `arb media-codectest`, each started after
# the radio screen: a radio skin left loaded starved their start on the YP3
# ("Not enough memory to play", 49.8 -> 25.3 KB free while playing)
HEAVY_CODECS = ("opus_510.opus", "vorbis_q10.ogg", "aac_320.m4a")
HEAVY_PLAY_S = 4                # themesweep: a heavy codec's start, then health
# backdrop: an image backdrop the run puts on the card, for a build whose
# backdrops give their memory back to the playback block (skin_backdrops.c
# HAVE_BACKDROP_YIELD): one colour no screen draws, exact in RGB565 (Rockbox
# dithers one that is not), under the built-in status bar and a Now Playing
# skin that shows it (BDROP_CFG): the built-in Now Playing has no backdrop
# (backdrop id -1, YP4 12/17), a loaded skin the setting's ("-")
BACKDROP_YIELD_SYMBOL = "skin_backdrops_yieldable"
BDROP_BMP = "t_bdrop.bmp"
BDROP_CFG = "t_bdrop.cfg"
BDROP_WPS = {f"{WPS_DIR}/t_bdrop.wps": "%X(-)\n%s%pc / %pt\n"}
BDROP_RGB = (0x60, 0x20, 0x98)
BDROP_SHOWN = 0.25              # of the screen's pixels in its colour: it shows
BDROP_GONE = 0.02               # and at most this once given back: no old pixels left
BDROP_SHOTS = 3                 # screenshots a second apart: a reload waits for a render
# MP3 first, the backdrop beside its block; each codec that borrows a block
# (Vorbis, Opus, WMA: TARGET_CODEC_EXTRA_SIZE; HE-AAC too, not in the
# codec set) plays with the backdrop given back, and MP3, AAC-LC (the heap
# ring, no lend) and FLAC after one have it back
BDROP_CODECS = ("mp3_320.mp3", "vorbis_q10.ogg", "mp3_320.mp3", "opus_510.opus",
                "wma_320.wma", "aac_320.m4a", "vorbis_q10.ogg", "flac_16_44.flac")
BDROP_LENDERS = (".ogg", ".opus", ".wma")
BDROP_MENU_PLAYS = 2            # the first plays shot over the menu, the rest over Now Playing
# Album art (albumart, HAVE_ALBUMART): covered tracks played as one
# playlist, so that each cover after the first loads while its track
# buffers behind the playing one, as in normal play: two by embedded
# pictures (ID3 APIC), the second a large source (decoded at the smallest
# IDCT scale), one by its folder's cover.jpg, last a Vorbis track (a codec
# that borrows a block) under that folder's cover. Each is one colour, its
# Now Playing box (AA_CFG) checked for it. Silence: a jack may feed someone.
ALBUMART_SYMBOL = "playback_current_aa_hid"
AA_DIR = "aa"
AA_CFG = "t_aa.cfg"
AA_WPS = f"{WPS_DIR}/t_aa.wps"
AA_PLAYLIST = "aa.m3u8"
AA_TRACK_S = 60                 # longer than a 240x296 screenshot (~48 s)
AA_TRACKS: tuple[tuple[str, tuple[int, int, int] | None, int], ...] = (
    # (path under AA_DIR, embedded cover's colour or None, its size)
    ("emb/1.mp3", (0xc0, 0x30, 0x30), 600),
    ("emb/2.mp3", (0x30, 0xa0, 0x40), 1600),
    ("folder/3.mp3", None, 0),
    ("folder/4.ogg", None, 0))
AA_FOLDER_RGB = (0x30, 0x50, 0xc0)       # folder/cover.jpg
AA_FOLDER_SIZE = 500
AA_SHOWN = 0.9                  # of the box's middle within AA_TOLERANCE: the cover shows
AA_TOLERANCE = 24               # JPEG, then RGB565 dithering
# aaheap: each theme's heap beside a cover, with tracks as music is
# encoded (44.1 kHz stereo; Vorbis's setup grows with its quality): an
# embedded cover on the MP3, the folder's on the Vorbis track. Silence.
AA_HEAP_DIR = "aaheap"
AA_HEAP_TRACKS: tuple[tuple[str, tuple[int, int, int] | None, list[str]], ...] = (
    # (path under AA_HEAP_DIR, embedded cover's colour or None, encoder)
    ("mp3_192.mp3", (0xc0, 0x80, 0x30),
     ["-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "0", "-write_id3v1", "0"]),
    ("vorbis_q5.ogg", None, ["-c:a", "libvorbis", "-q:a", "5"]))
AA_HEAP_COVER = 500             # both covers' side: a common download's size
CODECTEST = f"/{media.CODECTEST_DIR}"            # `arb media-codectest`
CODEC_EXT = re.compile(r"\.(mp3|flac|m4a|tta|aiff|au|wav|wv|ac3|spx|ape|ogg|opus)$")
PROBE = f"{CODECTEST}/flac_16_44.flac"          # an SD codec: are the modules this build's?
UNSUPPORTED = f"{CODECTEST}/wma_320.wma"        # WMA: no codec on master
STRESS = "/stress"                              # `arb media-stress`
STRESS_PLAYLIST = f"/{media.STRESS_PLAYLIST}"
STRESS_RATES = {48000: re.compile(r"_48k?\."), 44100: re.compile(r"_44[._]")}   # by name
ROCKS = "/.rockbox/rocks"
PLUGIN_DIRS = ("games", "apps", "demos")
# xrick: without Rick Dangerous's data files (nobody ships them) it only
# splashes an error and returns OK, which KNOWN_PLUGIN_ERRORS cannot match.
# db_commit: random keys reach Auto commit (DB_NOCOMMIT: no commit again),
# Restore and Destroy
PLUGIN_SKIP = ("battery_bench.rock", "lastfm_scrobbler.rock", "xrick.rock", "db_commit.rock")
VIDEO_DIR = "/video"
VIDEO_PLAYER = f"{ROCKS}/viewers/videoplayer.rock"
VIDEO_CFG = f"{ROCKS}/viewers/videoplayer.cfg"     # its settings, next to it
VIDEO_EXT = (".avi", ".mkv", ".mp4", ".mov")
MPEG_PLAYER = f"{ROCKS}/viewers/mpegplayer.rock"
MPEG_EXT = (".mpg", ".mpeg", ".mpv")
RECORDINGS = "/recordings"
CARD_S = 180                    # a mass storage boot that puts the settings files on the card
LIBRARY_DEPTH = 3               # folder levels library_track() looks in, the root's included
LIBRARY_LS = 12                 # and the listings it may take

# The player
MAIN_MENU = ("files", "database", "resume", "settings", "recording", "fm",
             "playlists", "plugins", "system", "shortcuts")    # root_menu.c's order
NO_DATABASE = "no database in this build (main_menu)"
HEAP_REFUSED = re.compile(r"(?i)not enough memory")    # a screen's refusal splash
# enum current_activity (misc.h), `health` act
ACT_MAINMENU, ACT_RECORDING, ACT_FM, ACT_DATABASE, ACT_PLUGIN = 1, 3, 4, 8, 14
ACT_WPS = 2
ACT_VIEWER = 5
ACT_FILEBROWSER = 7
ACT_NAMES = ["?", "main menu", "WPS", "recording", "FM", "playlist viewer",
             "settings", "files", "database", "plugins", "quickscreen", "pitch",
             "option select", "playlists", "plugin", "context menu", "system",
             "time/date", "bookmarks", "shortcuts", "id3 info", "usb"]
AUDIO_PLAYING, AUDIO_PAUSED = 1, 3          # audio_status()
MUSIC_LEFT_MS = 60_000      # music(): what a step's music must have left
MUSIC_TRIES = 4             # music(): tracks played to find one with that
FM_KHZ = (98100, 101500, 104300, 92500, 88700)
VOLUME_DB = -20                 # the default [targets.NAME] volume_db
VOLUME_FLOOR_DB = -200          # below every player's floor: the shell clamps it
AMP_OFF_S = 5.5                 # amp: off by then after a stop: the mixer's 3 s of silence
                                # (pcm_mixer.c, max_idle_frames), then a second's grace
SHELL_LINE = 127                # apps/dev_shell.c sh_rx[128]: longer lines are cut
SEL_TRIES = 4                   # corrections a menu walk makes at one level
SEL_SETTLE_S = 0.4              # `sel` unchanged this long: the UI took its keys
SEL_READS = 10                  # and how many reads wait for that
PLUGIN_OPEN_S = 8               # a plugin opened by a key loads from the card within this
SEL_ITEM_MAX = 47               # `sel` item text kept (dev_shell.c drawn_list.item)
SEL_TITLE_MAX = 31              # `sel` title text kept (drawn_list.title)
DB_COMMIT_DELAYED = "Please reboot to enable"   # LANG_PLEASE_REBOOT, root_menu.c
DB_NOCOMMIT = "database_commit.ignore"  # in /.rockbox: tagcache cancels every commit
DB_NOT_READY = "Database is not ready"   # LANG_TAGCACHE_BUSY, root_menu.c

# A message (splash, prompt) that reports a failure ("No files" is an empty
# list's notice, as an empty Shortcuts menu shows; "No file" is not)
ERROR_MSG = re.compile(r"(?i)error|fail|not enough|memory|cannot|can't|couldn't|unable|"
                       r"invalid|corrupt|incompatible|wrong|not found|unsupported|leak|"
                       r"denied|too (big|large|long)|no file(?!s)|panic|bad ")
# What random keys provoke on any player: they accept an empty (or "/", "..")
# name in a keyboard, which upstream refuses with FORC_UNKNOWN_FAILURE
# (apps/fileop.c prompt_name()); a failing mkdir or rename reports ten times
# its error, never -1
RANDOM_KEY_MSG = re.compile(r"(?i)^(create directory|rename) failed \(-1\)$")
# Plugins that end in "Plugin returned error" when started without their data
# or a file (upstream behaviour): the splash that explains it, None if none
KNOWN_PLUGIN_ERRORS: dict[str, str | None] = {
    "dict.rock": r"Failed to open index",                      # no dictionary
    "xworld.rock": r"data files missing|res_allocMemBlock",     # no game data
    "mp3_encoder.rock": None,                                   # a .wav viewer
    "imageviewer.rock": r"No supported files|No file|Unsupported file",
    "random_folder_advance_config.rock": r"folder_advance_list",
    "xrick.rock": r'unable to open "filelist\.dat"',           # no game data
    "alarmclock.rock": r"No track to resume",                   # nothing played yet
}
# Plugins that refuse every way out in a state random keys can leave them in
# (upstream behaviour), and the splash that says so: Sudoku keeps a board
# with a conflict, its quit and its menu both check (TS17 sweep, step 492)
KNOWN_EXIT_REFUSALS: dict[str, str] = {
    "sudoku.rock": r"^Illegal move!$",
}
# Error splashes a plugin shows, as upstream does, for an action random keys
# reach: Key Remap will not save a keymap with fewer than four entries, and
# the one it starts with is empty (keyremap_save_current(); TS17 sweep 28)
KNOWN_PLUGIN_SPLASHES: dict[str, str] = {
    "keyremap.rock": r"^Error Saving$",
}
# Random keys also start plugins: their known splashes count for them too
# (YP3 gate torture step 552: monkey in xrick without its game data)
RANDOM_KEY_MSGS = re.compile("|".join(
    [RANDOM_KEY_MSG.pattern] + [f"(?:{p})" for p in (*KNOWN_PLUGIN_ERRORS.values(),
                                                    *KNOWN_PLUGIN_SPLASHES.values()) if p]))
# the debug menu's question before its reboot to the download mode
DOWNLOAD_MODE_ASK = "yesno: Reboot to USB download mode?"
SHARED_EXPECTED_MSGS = {"monkey": RANDOM_KEY_MSGS, "crawl": RANDOM_KEY_MSGS}
CODEC_ERRORS = re.compile(r"codec load \d+ failed|ov_open failed|codec header error|"
                          r"no matching image|EOM|not enough memory")
VIDEO_DROP_MAX = 0.05           # the Video Player's dropped share of due pictures
DECODE_FRAMES = 200000          # a track's hash covers its first this many frames
CODECTEST_PLAY_S = 12           # codectest: each file played this long...
CODECTEST_STOP_S = 1            # ...and a hash its stop cut short logged within this
LINEIN_STEADY_DB = 1.0          # the tone's level within a step
LINEIN_DB = 2.0                 # ...and against earlier steps
LINEIN_ONSET_S = 6              # the tone is heard within this of the play command
SLIP_MIN_S = 4                  # whole tone seconds in a row a slip check needs
HOUR_S = 3600                   # linein-hour: the tone this long on repeat...
HOUR_WINDOW_S = 120             # ...judged in windows (the capture's ring keeps 300 s)
REPEAT_ONE = 2                  # settings.h repeat_mode
VOLUME_STEPS = (3, 6, 10, 15)   # dB below volume_db the volume step plays the tone at
VOLUME_TOL_DB = 1.0             # ...and how far the level's move may be off it
FILL_COLOURS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255), (0, 0, 0),
                (255, 255, 0), (0, 255, 255), (128, 64, 192))
FILL_TRIES = 3                  # fills and reads again of the rows the UI redrew
HANG_WAIT_S = 30                # the shell's wait on `hang` before the player counts as gone
USBCYCLE_BACK_S = 90            # the shell back within this of a `usbcycle` (and 15 s)
USBSTORAGE_S = 120              # usb_disk(): the player ends its USB session after this...
USBSTORAGE_CARD_S = 60          # ...and the card shows up on this PC within this of its start
# usbconfig: harmless settings with a visible effect, by config name, and their values
USB_CONFIG_SETTINGS = {"show icons": ("on", "off"), "scrollbar": ("off", "left", "right")}
RELOAD_SYMBOL = "settings_usb_disconnected"     # builds that load a config.cfg changed over USB
VIEW_SYMBOL = "gui_synclist_set_view"   # builds whose lists keep their scroll over a pull
PULL_OVER_SYMBOL = "root_menu_now_playing_over"  # builds whose pulled Now Playing goes back
CONFIG_FILES = ("config.cfg", "config.cfg.new")     # the settings, and the .new a save leaves
WAKE_ALARM_MIN = 2              # wake: the alarm this many minutes on (its minute's start)
WAKE_OFF_S = 60                 # ...the player off within this of `poweroff`
WAKE_BACK_S = 420               # ...and back on the host within this: the alarm, the
                                # cold boot and its return without a host config
DAC_GAIN_DB = 1.0               # dac: gain at 1 kHz against the saved result
DAC_FR_DB = 0.5                 # ...the response 50 Hz-15 kHz, re 1 kHz
DAC_WORSE_DB = 3.0              # ...THD+N at -20..-6 dBFS, noise (A), crosstalk: no worse by more
# ...crosstalk below this is the bench's noise, not a channel's leak (TS17:
# -60 dB at 1 kHz is ~-89 dBFS under -69 dBFS(A) of noise, and read -57)
DAC_XT_FLOOR_DB = -50.0
DAC_THDN_STEPS = (-20.0, -10.0, -6.0)
DAC_FR_BAND = (50.0, 15000.0)
FOLDER_BUDGET_S = 3             # next/previous folder plays within this
FOLDER_WAIT_S = 20              # ...and is waited for this long
RTC_EVERY_S = 600               # the player's clock read every ~10 min
RTC_SLACK_S = 2.0               # `date`'s whole seconds and the shell's round trip
RTC_PPM = 100                   # drift allowed, ~8.6 s a day
RTC_JUMP_S = 30                 # a change this big between readings was a clock set
RTC_SET_S = 60                  # the start sets a clock this far from this PC's
RTC_RATE_S = 120                # rtc: the clock read twice this far apart...
RTC_RATE_SLACK_S = 3.0          # ...gains no more on this PC's (`date`: whole seconds,
                                # the RTC read once a second)
DATE_LINE = re.compile(r"(\d{4})-(\d\d)-(\d\d) (\d\d):(\d\d):(\d\d) wday")
# `mem`'s per-thread line (apps/dev_shell.c); a thread name may hold spaces
STACK_LINE = re.compile(r"thread \d+ (.+?)\s+prio \S+ stack peak (\d+)%")
STACK_FULL_PCT = 90             # a stack this full is one deep call from overflowing
# Keys (`keys`): + held 1 s, * held 1.2 s from the live key state; UL = Home
MONKEY_KEYS = ["U", "D", "L", "R", "S", "U+", "D+", "L+", "R+", "S+", "100", "400"]
MONKEY_WEIGHTS = [5, 5, 5, 5, 4, 1, 1, 1, 1, 1, 2, 2]
# Out of a plugin: ported games' pause gesture (Select+Up held) then Quit, the
# last item (Up wraps to it), again for a start menu, once more after a banner
# (games clear the key queue between levels); menus, long Select, Left; out of
# a keyboard (long Left) and Text Editor's unsaved-changes menu; the
# puzzles' pause, Select+Down tapped (sgt-puzzles' BTN_PAUSE on YP3_PAD;
# held, it would spill into the menu), then Quit; Quit, last, in a menu that
# keeps its last pick and ignores Back (Bubbles: Up wraps to the end only
# from the top; a held key stops at the end, its repeats never wrap), from
# up to two levels down (Codebuster: an option under its Settings); a long
# Select menu that opens on its second item with Quit two below (MazezaM's,
# on Retry level); two long Selects, Left, then Quit, the last item, Down
# held 2 s (Xobox on YP3_PAD: a Select release toggles its pause and long
# Select opens its menu only unpaused, so the first may only resume; a list
# ignores the second, TS17 sweep step 496. MazezaM's exit opens it unpaused
# and picks Speed, where Left cancels; in the menu Left only reopens it, at
# the item it kept, from which Down's repeats stop on Quit: TS17 sweep 28
# step 492, every pass from that state); last, the Select+Left chord three times
# (Rockpaint's quit on YP3_PAD and the only way out of its dialogs; a
# half-drawn shape takes one press more); the YP3 pad's menu chord, Up+Left,
# then Quit, the last item (PictureFlow, where Left scrolls the covers and is
# never Back); then Up+Left twice (RockTrack: its editors to its start menu,
# then out); last, Left, Up and Select, then Up held (LRC Player: long Select
# opens its Timetag Editor, which only Left leaves, through "Save Changes?"
# when a tag moved, where Up wraps to Discard; its lyrics screen quits only
# on Up held, Now Playing's Stop; TS17 sweep 28 step 15); Select+Down, then
# the pause gesture and Quit (Terrario: a Down tap in play opens its
# inventory, which only Select+Down leaves, and the chords before reopen
# it; TS17 sweep 28 step 475); last, Up+Left twice then Quit (a yes/no
# that a plugin's Select opened: Up+Left says no, then opens the menu;
# every exit before ends in a Select that asks again: PictureFlow's "Erase
# dynamic playlist?", TS17 torture 2026-12-12 step 1177)
PLUGIN_EXITS = ["SU* 800 U S", "U S", "4000 SU* 800 U S", "U S", "U S L S+ U S L L",
                "L+ S+", "U+ S", "SD 800 U S", "D S U S", "L 300 L 300 D+ S",
                "L+ 300 L 300 U S",
                "S+ 300 D 300 D 300 S", "S+ 300 S+ 300 L 300 D++ S",
                "SL 300 SL 300 SL", "UL 500 U S", "UL 300 UL", "L 300 U S 300 U+",
                "SD 800 SU* 800 U S", "UL 500 UL 500 U S"]
# The Video Player's way out of any of its screens. First the menu's Quit
# from a playing video (Select held opens the menu on its first item, Up
# wraps to Quit), with Up as each of the turns of a landscape picture sees
# it. The rest is a word that quits from every state of a model of its keys
# (tests/torture/test_video_exit.py: playing, its menu at any item or its
# file info card, turned either way or not, with or without sound, captions
# and audio tracks), found by a search over that model. The exits above
# wander once the menu is open part-way down: each Up and Select acts on
# the next item up, and "Turn video" turns the keys (TS17 torture ac-t1
# step 65, after the monkey opened a video).
VIDEO_EXIT: str = ("S+ U S S+ R S S+ L S "
                   "S S+ L S L L S S+ R S U U S U U S S+ U S S+ U S L L S S+ L S L L S "
                   "L L S S+ L S")
# Before Home: Back presses, then plugin exits, for screens that ignore Home
HOME_FIRST_KEYS = ["", "L 300 L 300 L 300 ", "SU* 800 U S ", "U S L S+ U S L L ", "L+ S+ ",
                   "U+ S "]
# The crawl: menu items it never runs (they lose data, power off or need hours)
CRAWL_SKIP = re.compile(r"(?i)shut ?down|power off|reboot|\breset\b|format|delete|erase|"
                        r"clear|initiali[sz]e|rebuild|update now|export|import|"
                        r"usb|write .*cfg|save .*(theme|settings)")
CRAWL_KEYS = ["U", "D", "L", "R", "S", "U+", "D+", "L+", "R+", "S+", "UL"]

# Bluetooth
BT_CONNECT_S = 25               # connect and reconnect deadline
BT_SCAN_S = 30                  # the player's inquiry and name requests end within
BT_GONE_S = 30                  # link loss seen (supervision timeout 20 s)
BT_SETTLE_S = 4                 # audio routing follows a status change
BT_RETRY_S = 900                # an adapter that did not answer at setup is tried again after
BT_OFF, BT_ON, BT_CONNECTED, BT_STREAMING = range(4)    # enum bt_status
SINK_BUILTIN, SINK_BT = 0, 1    # enum pcm_sink_ids
BT_BITPOOL_OK = 47              # the stream to this PC climbs back to this...
BT_BITPOOL_S = 45               # ...within this (at the desk: 35 -> 53 in ~25 s)
AVRCP = ["Play", "Pause", "Next", "Previous", "VolumeUp", "VolumeDown", "Stop",
         "FastForward", "Rewind"]
AVRCP_WEIGHTS = [4, 4, 3, 3, 2, 2, 1, 1, 1]
PLAYER_NAME = "Rockbox"         # the player's Bluetooth name starts with this
CAPTURE_S = (4, 6)              # bt-capture records this many s of the tone's loud part,
CAPTURE_FROM_MS = (1500, 3000)  # starting this far into it (its start was heard by then)
CAPTURE_GAP_MS = 10             # a shorter dip is not a dropout
TONE_HZ = (1000.0, 1500.0)      # the tone file's left and right channels
TONE_HZ_TOL = 0.02
HEADSET_CYCLE_S = 120           # a bt-headset cycle's limit (plus HEADSET_SPARE_S)
HEADSET_SPARE_S = 60
HID_LIMIT_S = 300
BT_USE_WAIT_S = 1200            # another run's lend, at the start: bt-headset's 8 cycles (8 *
                                # HEADSET_CYCLE_S + HEADSET_SPARE_S) and its take-back
HID_KEYS = ["up", "down", "left", "right", "b", "home"]     # never A: it selects
HID_DS4_KEYS = ["l1", "r1", "l2", "r2"]


# ---------------------------------------------------------------- replies

@dataclass(frozen=True)
class Status:
    """`status`: audio_status() (-1: no line), elapsed and length in ms, the
    rate and the track's path ("-" for none)"""

    audio: int
    elapsed: int
    length: int
    hz: int
    path: str


def parse_status(lines: Iterable[str]) -> Status:
    for ln in lines:
        if m := re.match(r"audio (\d+) elapsed (\d+)/(\d+) ms (\d+) Hz .* file (.*)$", ln):
            return Status(int(m[1]), int(m[2]), int(m[3]), int(m[4]), m[5])
    return Status(-1, 0, 0, 0, "-")


def same_item(shown: str, name: str, kind: str = "") -> bool:
    """A menu item as the tree names it: a setting that shows its value
    ("Bluetooth: On") matches with any value (YP3 gate torture bt-onoff
    727: the walk sought "Bluetooth: On" with Bluetooth off). A setting's
    (KIND S) name runs on into its config name after a space ("Precut eq
    precut"): the shown text then a space starts it."""
    if shown == name or (kind == "S" and shown and name.startswith(shown + " ")):
        return True
    label, sep, _ = name.partition(": ")
    return bool(sep) and shown.startswith(label + sep)


def progress_ms(s1: Status, s2: Status) -> int:
    """How far playback moved from S1 to S2: across a track change (to the
    next track, or the same one again) the rest of the first plus the second's"""
    if s2.path != s1.path or s2.elapsed < s1.elapsed:
        return s1.length - s1.elapsed + s2.elapsed
    return s2.elapsed - s1.elapsed


def parse_msgs(lines: Iterable[str]) -> tuple[int | None, list[tuple[str, str]]]:
    """`msgs AFTER`: the next number (None: a build without `msgs`) and each
    message as (kind, text); kind "lost" with the count of those the
    player's list no longer held"""
    nxt, out = None, []
    for ln in lines:
        if m := re.match(r"msg \d+ (\w+) (.*)$", ln):
            out.append((m[1], m[2]))
        elif ln.startswith("msgs lost "):
            out.append(("lost", ln.split()[-1]))
        elif ln.startswith("msgs next "):
            nxt = int(ln.split()[-1])
    return nxt, out


@dataclass(frozen=True)
class Sel:
    """`sel`: the list drawn last"""
    index: int      # its selected item, from 0
    count: int
    draws: int      # lists drawn so far
    item: str       # the selected item's text (SEL_ITEM_MAX characters)
    title: str = ""     # the list's title (31 characters)
    list: int | None = None     # the list's address (None: a build without it)
    at: int | None = None       # its scroll (px on a touchscreen; None: a build without it)
    hidden: bool = False        # no row shows selected (a touch scroll left it so)


def parse_sel(lines: Iterable[str]) -> Sel | None:
    """`sel` "sel N/COUNT draw D [list ADDRESS [at Y [hidden]]] | TITLE |
    ITEM" (None: a build without it)"""
    for ln in lines:
        if m := re.match(r"sel (-?\d+)/(\d+) draw (\d+)(?: list ([0-9a-f]+))?"
                         r"(?: at (-?\d+)( hidden)?)? \|(.*)\|(.*)$", ln):
            return Sel(int(m[1]), int(m[2]), int(m[3]), m[8].strip(), m[7].strip(),
                       int(m[4], 16) if m[4] else None, int(m[5]) if m[5] else None,
                       bool(m[6]))
    return None


def parse_setting(lines: Iterable[str], name: str) -> str | None:
    """`set NAME`: the setting's value as a .cfg line gives it, "NAME:
    VALUE" (None: no setting by that config name)"""
    return next((ln[len(name) + 2:] for ln in lines if ln.startswith(f"{name}: ")), None)


def message_problems(msgs: list[tuple[str, str]],
                     *expected: re.Pattern[str] | None) -> list[str]:
    """The messages that read as errors, but those EXPECTED (what the step's
    scenario provokes) and the known plugin errors (a plugin's "returned
    error" and the splash before it). Messages the player's ring lost may
    have held what explains these: the count follows them (TS28 long1 step
    87, the image viewer's "returned error" lost)"""
    known = [why for kind, text in msgs if kind == "plugin" and "returned error" in text
             for rock, why in KNOWN_PLUGIN_ERRORS.items() if f"/{rock} " in text]
    bad = []
    for kind, text in msgs:
        if kind in ("decode", "video", "lost") or not (kind == "plugin" or ERROR_MSG.search(text)):
            continue
        if any(e and e.search(text) for e in expected):
            continue
        if known and (any(f"/{r} " in text for r in KNOWN_PLUGIN_ERRORS)
                      or text == "Plugin returned error"
                      or any(w and re.search(w, text) for w in known)):
            continue
        bad.append(f'{kind} "{text}"')
    if bad and (lost := sum(int(t) for kind, t in msgs if kind == "lost")):
        bad.append(f"{lost} messages lost before these")
    return bad


def parse_battery(lines: Iterable[str]) -> tuple[int, int, bool] | None:
    """`bat`: (mV, %, charging)"""
    for ln in lines:
        if m := re.match(r"battery (-?\d+) mV (-?\d+)% charging=(\d) power=(\d)", ln):
            return int(m[1]), int(m[2]), m[3] == "1"
    return None


def ls_entries(lines: Iterable[str]) -> list[str]:
    """`ls DIR`: the entries' names, "NAME/" for a folder (lines "  NAME
    SIZE"; a name with ':' is a log line in between, no FAT name)"""
    names = [ln[2:].rsplit(" ", 1)[0] for ln in lines if ln.startswith("  ") and " " in ln[2:]]
    return [n for n in names if ":" not in n and "\n" not in n]


def r32_words(lines: Iterable[str]) -> list[int]:
    """`r32 ADDR N`: the words, from lines "ADDR: VALUE" (hex)"""
    return [int(m[1], 16) for ln in lines if (m := re.match(r"[0-9a-f]{8}: ([0-9a-f]{8})$", ln))]


@dataclass(frozen=True)
class MenuNode:
    path: str       # Down presses per level after Home, e.g. "3.2.1"
    kind: str       # M menu, S setting, F function, V value, ...
    name: str


def parse_menutree(lines: Iterable[str]) -> list[MenuNode]:
    """`menutree`: lines "mt PATH TYPE NAME [CFG]\""""
    return [MenuNode(m[1], m[2], m[3]) for ln in lines
            if (m := re.match(r"mt ([\d.]+) (\w) (.*)$", ln))]


@dataclass(frozen=True)
class BtState:
    status: int                 # enum bt_status
    sink: int                   # enum pcm_sink_ids
    irq: int                    # IRQ stack bytes used
    irq_size: int
    addr: str | None            # the device on link 0


def fm_periods(text: str) -> tuple[int, int, int] | None:
    """`fmmon`: (capture periods, overruns: periods the full ring dropped,
    times the monitor ran dry and played silence)"""
    m = re.search(r"periods=(\d+) consumed=\d+ over=(\d+) under=(\d+)", text)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def parse_bt_status(lines: Iterable[str]) -> BtState | None:
    st, addr = None, None
    for ln in lines:
        if m := re.search(r"status (\d+) sink (\d+), irq stack used (\d+) of (\d+)", ln):
            st = (int(m[1]), int(m[2]), int(m[3]), int(m[4]))
        if m := re.search(r"bt connected 0: ([0-9A-F:]{17})", ln):
            addr = m[1]
    return BtState(*st, addr) if st else None


def no_folder_skip(keys: Iterable[str]) -> list[str]:
    """Now Playing takes a skip tap followed within 1 s by a seek hold (R R+,
    L L+) as next/previous folder: a whole-card search (~7 s without a
    dircache) that health counts as a stall. 1.5 s goes before such a hold."""
    out: list[str] = []
    last = None
    for k in keys:
        if k in ("R+", "L+") and last in ("R", "L"):
            out.append("1500")
        out.append(k)
        if not k.isdigit():
            last = k
    return out


def mass_storage_up(vid: str, pid: str, port: str | None = None) -> bool:
    """Whether the USB device VID:PID (a dev build's shell IDs; on PORT if
    pinned) is a mass storage device (class 08) instead"""
    return any(d.ids == f"{vid}:{pid}" and "08" in d.classes and (port is None or d.name == port)
               for d in usbport.devices())


def write_card_file(dest: Path, content: str | bytes) -> None:
    """A card_files() file, text or not"""
    if isinstance(content, bytes):
        dest.write_bytes(content)
    else:
        dest.write_text(content)


def bdrop_bmp(lcd: Lcd) -> bytes:
    """The backdrop scenario's image: the screen's size in BDROP_RGB"""
    buf = io.BytesIO()
    Image.new("RGB", (lcd.width, lcd.height), BDROP_RGB).save(buf, "BMP")
    return buf.getvalue()


def backdrop_share(im: Image.Image) -> float:
    """The share of IM's pixels in the backdrop's colour, at RGB565's precision"""
    px = np.asarray(im.convert("RGB"), dtype=np.int16)
    return float((np.abs(px - np.array(BDROP_RGB, dtype=np.int16)) <= 8).all(axis=2).mean())


def aa_box(lcd: Lcd) -> tuple[int, int, int]:
    """The albumart skin's cover box: its left, top and side"""
    side = min(lcd.width, lcd.height) // 2
    return (lcd.width - side) // 2, lcd.height // 10, side


def aa_wps(lcd: Lcd) -> str:
    """The albumart scenario's Now Playing: the cover in aa_box, the time"""
    x, y, side = aa_box(lcd)
    return (f"%wd\n%V({x},{y},{side},{side},-)\n%Cl(0,0,{side},{side},c,c)\n%Cd\n"
            f"%V(0,{y + side + 4},-,-,-)\n%s%pc / %pt\n")


def aa_jpeg(rgb: tuple[int, int, int], side: int) -> bytes:
    """A baseline JPEG cover, SIDE pixels square, in one colour"""
    buf = io.BytesIO()
    Image.new("RGB", (side, side), rgb).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def id3_cover(jpeg: bytes, title: str) -> bytes:
    """An ID3v2.3 tag with TITLE and JPEG as its front cover (APIC)"""
    def frame(fid: bytes, body: bytes) -> bytes:
        return fid + len(body).to_bytes(4, "big") + b"\0\0" + body
    frames = (frame(b"TIT2", b"\0" + title.encode()) +
              frame(b"APIC", b"\0image/jpeg\0\x03\0" + jpeg))
    size = bytes((len(frames) >> shift) & 0x7f for shift in (21, 14, 7, 0))
    return b"ID3\x03\0\0" + size + frames


@functools.cache
def aa_media() -> dict[str, bytes]:
    """The albumart scenario's files under AA_DIR: AA_TRACKS (AA_TRACK_S of
    silence), their embedded covers, the folder's cover.jpg"""
    files = {"folder/cover.jpg": aa_jpeg(AA_FOLDER_RGB, AA_FOLDER_SIZE)}
    with tempfile.TemporaryDirectory() as tmp:
        for name, rgb, side in AA_TRACKS:
            out = Path(tmp) / PurePosixPath(name).name
            codec = (["-c:a", "libvorbis", "-q:a", "2"] if out.suffix == ".ogg" else
                     ["-c:a", "libmp3lame", "-b:a", "32k", "-id3v2_version", "0",
                      "-write_id3v1", "0", "-write_xing", "0"])
            subprocess.run([*media.FFMPEG, "-f", "lavfi", "-i",
                            f"anullsrc=r=22050:cl=mono:d={AA_TRACK_S}",
                            "-map_metadata", "-1", *codec, str(out)], check=True)
            data = out.read_bytes()
            if rgb:
                data = id3_cover(aa_jpeg(rgb, side), PurePosixPath(name).stem) + data
            files[name] = data
    return files


@functools.cache
def aa_heap_media() -> dict[str, bytes]:
    """aaheap's files under AA_HEAP_DIR: AA_HEAP_TRACKS (AA_TRACK_S of
    44.1 kHz stereo silence), their embedded covers, the folder's cover.jpg"""
    files = {"cover.jpg": aa_jpeg(AA_FOLDER_RGB, AA_HEAP_COVER)}
    with tempfile.TemporaryDirectory() as tmp:
        for name, rgb, codec in AA_HEAP_TRACKS:
            out = Path(tmp) / name
            subprocess.run([*media.FFMPEG, "-f", "lavfi", "-i",
                            f"anullsrc=r=44100:cl=stereo:d={AA_TRACK_S}",
                            "-map_metadata", "-1", *codec, str(out)], check=True)
            data = out.read_bytes()
            if rgb:
                data = id3_cover(aa_jpeg(rgb, AA_HEAP_COVER), PurePosixPath(name).stem) + data
            files[name] = data
    return files


def aa_share(im: Image.Image, lcd: Lcd, rgb: tuple[int, int, int]) -> float:
    """The share of the cover box's middle (its inner three fifths) in RGB"""
    x, y, side = aa_box(lcd)
    m = side // 5
    px = np.asarray(im.convert("RGB"), dtype=np.int16)[y + m:y + side - m, x + m:x + side - m]
    return float((np.abs(px - np.array(rgb, dtype=np.int16)) <= AA_TOLERANCE).all(axis=2).mean())


def image_has(image: Path, symbol: str) -> bool:
    """IMAGE is an ELF that defines SYMBOL: the build has what that code does"""
    return image.suffix == ".elf" and image.is_file() and symbol in Elf(image).symbols


def reloads_config(image: Path) -> bool:
    """IMAGE loads a config.cfg changed over USB as the session ends
    (HAVE_USB_SETTINGS_RELOAD, apps/settings.c): an ELF with RELOAD_SYMBOL"""
    return image_has(image, RELOAD_SYMBOL)


def set_cfg_line(text: str, name: str, value: str) -> str:
    """TEXT, a .cfg file, with NAME's lines set to VALUE, their line ends
    kept; one appended if it has none (a save leaves out a setting at its
    default)"""
    eol = "\n" if "\n" in text and "\r\n" not in text else "\r\n"
    out, found = [], False
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        key, colon, _ = body.partition(":")
        mine = bool(colon) and key.strip().lower() == name.lower()
        out.append(f"{name}: {value}{line[len(body):]}" if mine else line)
        found |= mine
    if not found:
        if out and not out[-1].endswith("\n"):
            out[-1] += eol
        out.append(f"{name}: {value}{eol}")
    return "".join(out)


def edit_config(root: Path, name: str, value: str) -> list[str]:
    """NAME set to VALUE in the card's /.rockbox/config.cfg and the .new a
    save leaves for the next boot (settings_load() renames it in: it is the
    newer), those of them there, with the card mounted at ROOT: their names"""
    done = []
    for f in CONFIG_FILES:
        path = root / ".rockbox" / f
        if path.is_file():
            text = path.read_bytes().decode(errors="surrogateescape")
            path.write_bytes(set_cfg_line(text, name, value).encode(errors="surrogateescape"))
            done.append(f)
    return done


def usb_screen_seen(log: Iterable[str]) -> bool:
    """The dev log's last `usbstorage` session reached the USB screen: its
    connect went through SYS_USB_CONNECTED, whose handler does the reload"""
    lines = list(log)
    starts = [i for i, ln in enumerate(lines) if "usbstorage: the card on USB" in ln]
    return bool(starts) and any("usbstorage: USB screen" in ln for ln in lines[starts[-1]:])


def parse_decode(text: str) -> tuple[str, int, str]:
    """A `decode` message, "HASH FRAMES PATH" (the path's last 60
    characters): the hash of a track's first FRAMES frames (DECODE_FRAMES,
    fewer if it ended or stopped first)"""
    h, frames, path = text.split(" ", 2)
    return h, int(frames), path


class DecodeHashes:
    """Decode hashes (`decode` messages): a play of PATH from its start must
    hash as earlier plays over as many frames"""

    def __init__(self) -> None:
        self.first: dict[tuple[str, int], str] = {}
        self.plays: Counter[tuple[str, int]] = Counter()
        self.diffs = 0

    def add(self, text: str) -> str | None:
        h, frames, path = parse_decode(text)
        ref = self.first.setdefault((path, frames), h)
        self.plays[(path, frames)] += 1
        if ref == h:
            return None
        self.diffs += 1
        return f"decode hash {h} differs from {ref} ({path}, {frames} frames)"

    def line(self) -> str:
        return (f"Decode hashes: {sum(self.plays.values())} plays of {len(self.plays)} "
                f"(file, frames), {sum(n > 1 for n in self.plays.values())} played more "
                f"than once, {self.diffs} differences")


class ClockWatch:
    """The player's clock against this PC's: each reading's offset (player
    minus PC, s) may drift RTC_PPM from the first. A jump between readings
    is a clock set (crawl's Time & Date) and is judged from afresh, unless a
    boot came in between: a reset must not move the clock."""

    def __init__(self) -> None:
        self.base: tuple[float, float] | None = None    # (time, offset) judged from
        self.last: tuple[float, float] | None = None
        self.sets = 0

    def due(self, now: float) -> bool:
        return self.last is None or now - self.last[0] >= RTC_EVERY_S

    def add(self, now: float, offset: float, booted: bool) -> str | None:
        last, self.last = self.last, (now, offset)
        if self.base is None or last is None:
            self.base = (now, offset)
            return None
        t0, base = self.base
        drift = offset - base
        if abs(drift) <= RTC_SLACK_S + RTC_PPM * 1e-6 * (now - t0):
            return None
        self.base = (now, offset)
        if abs(offset - last[1]) > RTC_JUMP_S and not booted:
            self.sets += 1
            return None
        how = "across a boot" if booted else f"{drift / (now - t0) * 1e6:+.0f} ppm"
        return f"clock off by {drift:+.0f} s after {(now - t0) / 3600:.1f} h ({how})"

    def line(self) -> str | None:
        if self.base is None or self.last is None:
            return None
        (t0, base), (t1, off) = self.base, self.last
        sets = f", {self.sets} clock sets" if self.sets else ""
        return f"Clock against this PC: {off - base:+.0f} s over {(t1 - t0) / 3600:.1f} h{sets}"


class StackPeaks:
    """Each thread's stack high-water mark (`mem`: % of its stack), the
    highest over the run. Read after every step, since a boot starts them
    afresh; a thread that reaches STACK_FULL_PCT is a problem once."""

    def __init__(self) -> None:
        self.peak: dict[str, int] = {}

    def add(self, lines: list[str]) -> list[str]:
        problems = []
        for m in (m for x in lines if (m := STACK_LINE.search(x))):
            name, pct = m[1], int(m[2])
            old = self.peak.get(name, 0)
            if pct > old:
                self.peak[name] = pct
                if pct >= STACK_FULL_PCT > old:
                    problems.append(f"thread {name}'s stack {pct}% used")
        return problems

    def line(self) -> str | None:
        if not self.peak:
            return None
        return "Stack peaks (% used, the run's highest): " + ", ".join(
            f"{n} {p}" for n, p in sorted(self.peak.items(), key=lambda kv: -kv[1]))


class VideoStats:
    """The Video Player's messages (apps/plugins/videoplayer/stats.c): at a
    play's end (`end=`), sound underruns or too many dropped pictures fail
    it, as does a fault of its second core"""

    def __init__(self) -> None:
        self.ends: list[dict[str, str]] = []

    def add(self, text: str) -> str | None:
        if text.startswith("cpu1 stopped"):     # its second core faulted (worker.c)
            return f"video: {text}"
        f = dict(re.findall(r"(\w+)=(\S+)", text))
        if "end" not in f:
            return None
        f["line"] = text.split(maxsplit=1)[0]
        self.ends.append(f)
        if f["line"] == "sound" and f["under"].split("/")[0] != "0":
            return f"video underruns {f['under']} (count/ms)"
        if f["line"] == "pics":
            due = int(f["shown"]) + int(f["drop"])
            if due >= 50 and int(f["drop"]) > VIDEO_DROP_MAX * due:
                return f"video dropped {f['drop']} of {due} pictures"
        return None

    def line(self) -> str | None:
        pics = [v for v in self.ends if v["line"] == "pics"]
        if not pics:
            return None
        sound = [v for v in self.ends if v["line"] == "sound"]
        due = sum(int(v["shown"]) + int(v["drop"]) for v in pics)
        idle = [int(v["idle"]) for v in pics]
        text = (f"Video: {len(pics)} plays, {sum(int(v['drop']) for v in pics)} of {due} "
                f"pictures dropped, {sum(int(v['late'].split('/')[0]) for v in pics)} late "
                f"(worst {max(int(v['late'].split('/')[1]) for v in pics)} ms), idle "
                f"{min(idle)}..{max(idle)}%")
        if sound:
            text += (f"; sound underruns {sum(int(v['under'].split('/')[0]) for v in sound)}, "
                     f"slowest read {max(int(v['read'].split('/')[0]) for v in sound)} ms")
        return text


class Coverage:
    """The crawl's graph of the UI, kept across runs: nodes "PATH NAME" (every
    main menu node, and "wps Now Playing"), each with its visits, the
    activities seen there and its edges: a key pressed there, how often, and
    the activities it led to"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.nodes: dict[str, dict[str, Any]] = (json.loads(path.read_text())
                                                 if path.exists() else {})

    def tried(self, key: str) -> int:
        edges = self.nodes.get(key, {}).get("edges", {})
        return sum(edges.get(k, {}).get("n", 0) > 0 for k in CRAWL_KEYS)

    def node(self, key: str, kind: str) -> dict[str, Any]:
        return self.nodes.setdefault(key, {"kind": kind, "visits": 0, "acts": [], "edges": {}})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.nodes, indent=1, sort_keys=True))

    def _ordered(self) -> list[tuple[str, dict[str, Any]]]:
        def order(kv: tuple[str, dict[str, Any]]) -> list[int]:
            p = kv[0].split()[0]
            return [int(x) for x in p.split(".")] if p[0].isdigit() else [-1]
        return sorted(self.nodes.items(), key=order)

    def summary(self) -> list[str]:
        edges = sum(1 for c in self.nodes.values() for e in c.get("edges", {}).values() if e["n"])
        lines = [f"{len(self.nodes)} nodes visited, {edges} of {len(self.nodes) * len(CRAWL_KEYS)} "
                 f"(node, key) edges tried, {sum(c['visits'] for c in self.nodes.values())} visits"]
        for k, c in self._ordered():
            es = " ".join(f"{key}>{','.join(map(str, e['to']))}"
                          for key, e in sorted(c.get("edges", {}).items()))
            lines.append(f"  {c['kind']} {k}  x{c['visits']}  act {c['acts']}  {es}")
        return lines

    def dot(self) -> list[str]:
        def act(a: int) -> str:
            return ACT_NAMES[a] if 0 <= a < len(ACT_NAMES) else str(a)
        lines = ["digraph crawl {", "  rankdir=LR; node [shape=box, fontsize=9];"]
        for k, c in self._ordered():
            lines.append(f'  "{k}";')
            lines += [f'  "{k}" -> "{act(to)}" [label="{key}", fontsize=8];'
                      for key, e in c.get("edges", {}).items() for to in e["to"]]
        return [*lines, "}"]


def coverage_file(t: Target) -> Path:
    return t.conf.path("menu_coverage", str(t.ws.build_dir / f"menu-coverage-{t.name}.json"))


# ---------------------------------------------------------------- this PC as the headset

class PcLink:
    """This PC's Bluetooth adapter as the player's headset, through BlueZ
    (bluetoothctl, busctl). While routing, the player's stream is kept on a
    null sink (made if missing, removed again). TRANSPORT: the adapter for
    Bumble ("" if none)."""

    def __init__(self, player: str, sink: str, transport: str = "") -> None:
        self.player, self.sink, self.transport = player.upper(), sink, transport
        self.adapter = ""
        self.path = ""                  # the player's D-Bus object, for AVRCP
        self.power_state = ""
        self.last_connect = ""
        self._stop = threading.Event()
        self._router: threading.Thread | None = None
        self._module = ""

    @staticmethod
    def ctl(*args: str, timeout: float = 20) -> str:
        try:
            return subprocess.run(["bluetoothctl", *args], capture_output=True, text=True,
                                  timeout=timeout, check=False).stdout
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def find(self) -> bool:
        """The adapter's address; whether the player is among its paired
        devices, with its D-Bus path"""
        try:
            tree = subprocess.run(["busctl", "--list", "tree", "org.bluez"], capture_output=True,
                                  text=True, timeout=20, check=False).stdout
        except (OSError, subprocess.TimeoutExpired):
            return False
        m = re.search(r"Controller ([0-9A-F:]{17})", self.ctl("show"))
        if not m:
            return False
        self.adapter = m[1]
        if self.player not in self.ctl("devices", "Paired"):
            return False
        dev = "dev_" + self.player.replace(":", "_")
        self.path = next((p for p in tree.split() if p.endswith(dev)), "")
        return bool(self.path)

    def powered(self) -> bool:
        return "Powered: yes" in self.ctl("show")

    def power(self, on: bool, secs: float = 10) -> bool:
        """Whether the adapter got there within SECS (BlueZ's PowerState, or
        Powered without it)"""
        want = "on" if on else "off"
        self.ctl("power", want)
        end = time.monotonic() + secs
        while True:
            show = self.ctl("show")
            m = re.search(r"PowerState: (\S+)", show)
            self.power_state = m[1] if m else ("on" if "Powered: yes" in show else "off")
            if self.power_state == want or time.monotonic() >= end:
                return self.power_state == want
            time.sleep(0.5)

    def others(self) -> list[str]:
        """Devices but the player connected to the adapter"""
        return [a for a in re.findall(r"Device ([0-9A-F:]{17})", self.ctl("devices", "Connected"))
                if a != self.player]

    def connected(self) -> bool:
        return bool(bluez.connected(self.player))

    def disconnect(self) -> None:
        self.ctl("disconnect", self.player)

    def remove(self) -> None:
        """BlueZ forgets the player (its link key, its trust)"""
        self.ctl("remove", self.player)

    @contextmanager
    def agent(self, log: Path, discoverable: bool) -> Generator[None]:
        """A bluetoothctl agent answering BlueZ's pairing prompts with yes, its
        lines in LOG. DISCOVERABLE: after remove() BlueZ no longer knows the
        player, and the adapter takes its page only while discoverable (page
        scan follows the paired devices)."""
        with (log.open("a", buffering=1) as f,
              pcsink.Agent(PLAYER_NAME, "NoInputNoOutput", f, discoverable=discoverable,
                           say=lambda text: f.write(text + "\n"))):
            yield

    def responsive(self) -> bool:
        """Whether the controller completes an HCI command (scan enable)"""
        ok = "succeeded" in self.ctl("discoverable", "on")
        self.ctl("discoverable", "off")
        return ok

    def reclaim(self, secs: float = 30) -> bool:
        """The adapter back with BlueZ after a Bumble peer had it: whether BlueZ
        has it, powered and answering within SECS"""
        end = time.monotonic() + secs
        attached = reset = False
        while time.monotonic() < end:
            if "Controller" in self.ctl("show"):
                if (self.powered() or self.power(True)) and self.responsive():
                    return True
                if not reset:
                    # wedged (2026-10-31: every command Busy, PowerState
                    # stuck in on-disabling)
                    bluez.give_back(self.transport, reset=True)
                    reset = True
                    time.sleep(6)
                    continue
            elif not attached and time.monotonic() > end - secs + 5:
                bluez.give_back(self.transport)     # still detached from btusb
                attached = True
            time.sleep(1)
        return False

    def usb_reset(self) -> bool:
        """A USB reset of the adapter, then BlueZ has it again: its links had
        come up with no data on them (LMP ran; the player's L2CAP never
        arrived), which BlueZ's and Bumble's HCI_Resets left as it was (TS17
        torture 9, 2026-11-05, after a bt-headset step). Then BlueZ powers it
        off and on: after one such reset the ATS2851 answered no page, even
        discoverable (HCI 04 from both players), until a power cycle
        (2026-12-12)"""
        bluez.give_back(self.transport, reset=True)
        time.sleep(6)
        return self.reclaim() and self.power(False) and self.power(True)

    def connect(self) -> None:
        self.last_connect = self.ctl("connect", self.player, timeout=40)

    def avrcp(self, method: str) -> None:
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["busctl", "call", "org.bluez", self.path, "org.bluez.MediaControl1",
                            method], capture_output=True, timeout=10, check=False)

    def start_routing(self) -> None:
        try:
            if bluez.sink_index(self.sink) is None:
                self._module = subprocess.run(
                    ["pactl", "load-module", "module-null-sink", f"sink_name={self.sink}"],
                    capture_output=True, text=True, timeout=10, check=False).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return
        self._router = threading.Thread(target=self._route, daemon=True)
        self._router.start()

    def _route(self) -> None:
        while not self._stop.wait(1.0):     # a new stream plays on the default sink till then
            bluez.route(self.player, self.sink)

    def stop_routing(self) -> None:
        self._stop.set()
        if self._router:
            self._router.join(timeout=30)
        if self._module:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["pactl", "unload-module", self._module], capture_output=True,
                               timeout=10, check=False)
            self._module = ""


# ---------------------------------------------------------------- the suite

class RockboxTorture(TortureSuite):
    """The torture run of a Rockbox dev build through the shared dev shell.
    Config ([targets.NAME]): bt_address, the player's BD_ADDR for the bt-*
    scenarios (with [bluetooth] sink and adapter); menu_coverage, the
    crawl's graph (default <paths.build>/menu-coverage-NAME.json);
    volume_db, the volume each boot sets and the wired tone plays at
    (default VOLUME_DB; a quiet output wants it higher, for the tone well
    above Line In's floor)."""

    main_menu: ClassVar[tuple[str, ...]] = MAIN_MENU
    slow_codecs: ClassVar[tuple[str, ...]] = ()
    stress_limits: ClassVar[tuple[str, ...]] = ()
    expected_msgs: ClassVar[Mapping[str, re.Pattern[str]]] = {}
    charge_limit: ClassVar[int | None] = None
    health_words: ClassVar[tuple[str, ...]] = ("plugin",)
    line_max: ClassVar[int] = SHELL_LINE
    home_swipe: ClassVar[str] = ""      # TOUCH_GESTURES: the stroke that goes Home
    back_swipe: ClassVar[str] = ""      # ...the one that goes Back
    pull_swipe: ClassVar[str] = ""      # ...the one that pulls Now Playing down
    wps_back_key: ClassVar[str] = ""    # ...and the key that leaves it as Back (player keys)
    power_key: ClassVar[str] = ""       # POWER_LOCK: the Power key (player keys)
    locked_key: ClassVar[str] = ""      # ...and a key pressed while locked (each player's own)
    touch_exits: ClassVar[tuple[str, ...]] = ()     # plugin exits by touch, after PLUGIN_EXITS
    lcd_dpi: ClassVar[int | None] = None    # the build's LCD_DPI (flick: the coast's floor)

    def __init__(self, target: Target, image: Path, **kw: Any) -> None:
        super().__init__(target, image, **kw)
        self.msg_next = 1               # the next `msgs` number (from 1 after a boot)
        self.pending: list[tuple[str, str]] = []    # messages a scenario read early
        self.last_msg = ""              # the last message's text read, of any step
        self.step_expected: list[re.Pattern[str]] = []  # and the ones this step may show
        self.card_deleted = ""          # a delete in card_dir this step's keys confirmed
        self.messages: Counter[tuple[str, str]] = Counter()
        self.msgs_lost = 0
        self.decodes = DecodeHashes()
        self.videos = VideoStats()
        self.clock = ClockWatch()
        self.stacks = StackPeaks()
        self.booted = False             # a boot since the last clock reading
        self.linein_db: list[float] = []
        self.battery: list[tuple[float, int, int, bool]] = []
        self.tree: list[MenuNode] | None = None
        self.sweep: list[str] | None = None     # pluginsweep's plugins still to run
        self.theme_sweep: list[str] | None = None   # themesweep's themes still to load
        self.aa_heap_sweep: list[str] | None = None     # aaheap's themes still to load
        self.cfg_saved = False
        self.coverage = Coverage(coverage_file(target))
        conf, bt = target.conf, target.ws.section("bluetooth")
        self.volume_db = conf.integer("volume_db", VOLUME_DB)
        self.btmon = bt.string("btmon", "")     # bt-* steps' HCI trace (bt.hcitrace)
        address = conf.string("bt_address") if "bt_address" in conf.data else None
        # --set bluetooth=on: the dev config can only hold the radio off, so
        # a setting turns it on, "bluetooth: on" in t_default.cfg, which
        # every boot loads (prepare) and no step's .cfg undoes; the dev
        # config gets bluetooth=card (no override, over boot_settings' off),
        # and the card's own value goes back at the end (wrap_up)
        self.bt_forced = self.run_settings.get("bluetooth") == "on"
        if self.bt_forced:
            self.run_settings["bluetooth"] = "card"
        self.bt_card: str | None = None     # bt_forced: the card's setting before the run
        # --set bluetooth=off: the player's radio stays off, so this PC is not
        # its headset this run (no bt-* step turns the radio on), and the
        # adapter stays free for other runs' Bumble steps
        self.bt_held_off = address is not None and self.run_settings.get("bluetooth") == "off"
        self.pc = (PcLink(address, bt.string("sink", "arb_null"), bt.string("adapter", ""))
                   if address and not self.bt_held_off else None)
        # A player on the FNB58 (its port is the meter's): a fast USB cycle
        # through the meter's passthrough once left a TS28 unconfigured (-71,
        # 12/10), so the cycles are left out while it is there
        m = usbport.meter(target.ws)
        self.on_meter = m.port if m and target.usb_port == m.port else ""
        have = {ROCKBOX} | (set() if self.on_meter else {USB_CYCLE})
        have |= {f for item, f in (("recording", RECORDING), ("fm", FM_RADIO))
                 if item in self.main_menu}
        if self.pc:
            have |= {BT_PC} | ({BT_BUMBLE} if self.pc.transport and have_bumble() else set())
        if target.failsafe(self.image):
            have |= {FAILSAFE}
        self.features = self.features | have
        if self.run_settings.get("speaker") == "0":
            # a night run (--set speaker=0): the image holds the amplifier
            # off, so amp can't run; and wake's alarm boots it through the
            # boot chain, with no run settings, so nothing would hold it
            self.features = self.features - {AMP, ALARM_WAKE}
        self.bt_known = False
        self.bt_off = ""                # why the bt-* scenarios do nothing this run...
        self.bt_retry = 0.0             # ...or until this (time.monotonic()), when set
        self.bt_recovering = False
        self.bt_lost = 0                # links a bt-* case let vanish on purpose
        self.bt_ignore: set[str] = set()    # health counters a bt-* case raises on purpose
        self.warming = False            # prepare()'s screen visit (its Home may boot again)
        self.bt_use = SharedLock(RADIO_USE)     # held shared from start(), exclusive while lent
        self.radio: DeviceLock | None = None    # the adapter's lease (plan)
        self.radio_to = ""              # who has the lease that this run did not get

    # ---- the card's dev folder

    @property
    def card_dir(self) -> str:
        """The dev build's folder on the card (Target.dev_dir)"""
        if not self.target.dev_dir:
            raise TortureError(f"{self.target.name}: no dev_dir (the build's DEV_CARD_DIR)")
        return self.target.dev_dir

    def card_path(self, name: str) -> str:
        return f"{self.card_dir}/{name}"

    @property
    def tone(self) -> str:
        """-15 dBFS for 10 s, then -27 dBFS"""
        return self.card_path("tone.mp3")

    @property
    def theme_cfgs(self) -> list[str]:
        return [*THEMES, self.card_path("t_default.cfg")]

    def cfgs(self) -> dict[str, str]:
        """The settings files the steps load, by name in card_dir"""
        files = dict(CFGS) | (GESTURE_CFGS if TOUCH_GESTURES in self.features else {})
        if self.charge_limit is not None:
            # in t_default.cfg, not a .cfg of its own: the dev shell's `cfg`
            # waits 5 s for the UI thread, and the boot's database update can
            # hold it longer, so a second `cfg` replaced the first (YP3
            # 2026-11-11: the limit never applied, every step charged above it)
            files["t_default.cfg"] += f"charge limit: {self.charge_limit}\n"
        if self.bt_forced:
            files["t_default.cfg"] += "bluetooth: on\n"
        files["t_nobar.cfg"] += f"sbs: {next(iter(FILL_SBS))}\n"
        if self.backdrop_yield:
            # lit throughout: a sleeping LCD keeps its last frame, and Now
            # Playing skips its updates, so a shot read the screen before a
            # track change (yp4-bdy-listen2: the menu, "Resume Playback")
            files[BDROP_CFG] = (f"wps: {next(iter(BDROP_WPS))}\nsbs: -\n"
                                f"backdrop: {self.card_path(BDROP_BMP)}\n"
                                "background color: 000000\n" + CFGS["t_lit.cfg"])
        if self.albumart:
            files[AA_CFG] = (f"wps: {AA_WPS}\nsbs: -\nbackdrop: -\n"
                             "album art: prefer embedded\n" + CFGS["t_lit.cfg"])
        return files

    @property
    def albumart(self) -> bool:
        """The build shows album art (HAVE_ALBUMART: albumart)"""
        return image_has(self.image, ALBUMART_SYMBOL)

    @property
    def backdrop_yield(self) -> bool:
        """The build's image backdrops give their memory back (backdrop)"""
        return image_has(self.image, BACKDROP_YIELD_SYMBOL)

    def card_files(self) -> dict[str, str | bytes]:
        """Every file the run puts on the card, by card path: cfgs() in
        card_dir, the lcdfill skin in WPS_DIR, with stress_limits the stress
        playlist without them, with backdrop_yield the backdrop's image and
        its Now Playing skin"""
        files: dict[str, str | bytes] = {self.card_path(name): text
                                         for name, text in self.cfgs().items()}
        files |= FILL_SBS
        if self.backdrop_yield:
            files[self.card_path(BDROP_BMP)] = bdrop_bmp(self.target.lcd)
            files |= BDROP_WPS
        if self.albumart:
            files[AA_WPS] = aa_wps(self.target.lcd)
            files |= {self.card_path(f"{AA_DIR}/{name}"): data
                      for name, data in aa_media().items()}
            files[self.card_path(f"{AA_DIR}/{AA_PLAYLIST}")] = "".join(
                f"{name}\n" for name, _, _ in AA_TRACKS)
            files |= {self.card_path(f"{AA_HEAP_DIR}/{name}"): data
                      for name, data in aa_heap_media().items()}
        if self.stress_limits:
            files[self.stress_playlist] = "".join(
                f"{STRESS}/{name}\n" for name, _, _ in media.STRESS
                if not name.startswith(self.stress_limits))
        return files

    @property
    def stress_playlist(self) -> str:
        """The stress playlist (`arb media-stress`), with stress_limits a
        copy in card_dir without them (card_files)"""
        return self.card_path("stress.m3u8") if self.stress_limits else STRESS_PLAYLIST

    def stress_files(self) -> list[str]:
        """The /stress files the player plays (not its stress_limits)"""
        return [f"{STRESS}/{e}" for e in ls_entries(self.sh(f"ls {STRESS}"))
                if re.search(r"\.\w+$", e) and not e.startswith(".")
                and not e.startswith(self.stress_limits)]

    # ---- the suite's hooks

    def plan(self, names: set[str]) -> None:
        """The adapter's lease, tried once, only if this run can draw a step
        that lends the adapter: a run that can't would hold it from the runs
        that can. Without it, those steps leave the run."""
        table = engine.scenarios_for(self)
        if not any(BT_BUMBLE in table[n].needs for n in names if n in table):
            return
        try:
            self.radio = lease(RADIO, 0, player=self.target.player).__enter__()
        except DeviceBusy:
            self.radio_to = leased_to(RADIO) or "another run"
            self.features = self.features - {BT_BUMBLE}

    def start(self, out: Path) -> None:
        if self.pc:         # the player streams to this PC from its boot on
            self.use_adapter()
            self.pc.start_routing()
        if self.do_boot:    # before the run takes the device lock: mass storage takes it
            self.put_card_files()
        super().start(out)

    def release(self) -> None:
        if self.pc:
            self.pc.power(True)         # a bt-pcpower step may have died
            self.pc.stop_routing()
        self.bt_use.release()
        if self.radio:
            self.radio.__exit__(None, None, None)
            self.radio = None

    def drop_links(self) -> None:
        """The player's BlueZ link, disconnected from this PC: the player can
        no longer answer for it (a hang, a power-off) or is about to go"""
        if self.pc and self.pc.connected():
            self.pc.disconnect()

    def use_adapter(self) -> None:
        """The adapter's use lock shared, for the run: a lend in another run
        holds it exclusive for a Bumble step's length"""
        if self.bt_use.take(exclusive=False):
            return
        print(f"torture: this PC's adapter is lent to a Bumble peer of another run: waiting up "
              f"to {BT_USE_WAIT_S // 60} min", flush=True)
        if not self.bt_use.take(exclusive=False, timeout=BT_USE_WAIT_S):
            self.bt_off = "this PC's adapter is lent to a Bumble peer of another run"

    def boot_settings(self) -> dict[str, str]:
        """The run settings of every boot (apps/dev_shell.c, the target's)"""
        return {}

    def boot_request(self) -> RunRequest:
        return RunRequest(self.image, 0, settings=self.boot_settings(), usb=True)

    def put_card_files(self, tone: bool = False) -> None:
        """The settings files into card_dir before the run's first boot, with
        the player booted from the run's image as USB mass storage; a player
        that puts them there at every boot overrides this. The tone too,
        made again (media.tone) if it is missing, TONE or not: a card
        without it skipped every pull that needs music (TS28 mpeg1216's
        pullclutch)."""
        if not self.target.has("storage"):
            raise TortureError(f"{self.target.name}: no USB mass storage to put the settings "
                               f"files into {self.card_dir} on its card")
        self.to_host()
        with self.target.mass_storage(CARD_S, self.image) as dev, card.mounted(dev) as mp:
            for path, text in self.card_files().items():
                dest = mp / path.lstrip("/")
                dest.parent.mkdir(parents=True, exist_ok=True)
                write_card_file(dest, text)
            mp3 = mp / self.tone.lstrip("/")
            if not mp3.exists():
                with tempfile.TemporaryDirectory() as tmp:
                    shutil.copyfile(next(f for f in media.tone(Path(tmp))
                                         if f.name == mp3.name), mp3)
        print(f"settings files in {self.card_dir} on the card")

    def prepare(self) -> None:
        self.msg_next, self.tree, self.booted = 1, None, True
        self.last_msg = ""              # a boot starts the firmware's messages afresh
        self.sh("dryoff")               # a menu power-off returns to the host
        self.sh("repeat 0")
        self.sh(f"vol {self.volume_db}")
        # the run's light look from the boot on: crawl restores the settings
        # it saved at its first step, and a YP3's default cabbiev2 then came
        # back after every crawl step, refusing Vorbis and Opus and taking
        # 35 KB of free memory
        if self.bt_forced and self.bt_card is None:
            self.bt_card = parse_setting(self.sh("set bluetooth"), "bluetooth")
            if self.bt_card is None:
                raise TortureError("--set bluetooth=on: the build has no Bluetooth setting")
        self.sh(f"cfg {self.card_path('t_default.cfg')}")
        super().prepare()
        # the boot-time database update stops playback and its commit takes
        # all free RAM: steps start after it
        for _ in range(300):
            if not self.health().num("db"):
                break
            time.sleep(2)
        # the recording screen loads the theme's skin for it at its first
        # visit and keeps it, like every skin (~68 KB on the TS17): a visit
        # now puts it in the free memory reference, not in a later step
        if not self.warming and "recording" in self.main_menu:
            self.warming = True
            try:
                if self.menu("recording") == ACT_RECORDING:
                    self.home()
                else:
                    self.heap_refused()     # no heap for it (the T28M): its splash is expected
            finally:
                self.warming = False

    def expected_return(self, records: Records) -> str | None:
        log = dict(records).get("dev log (tail)", "")
        if "power_off() (dry run" in log:
            return "SHUTDOWN (menu power-off, expected)"
        # random keys in the debug menu: its reboot to the download mode,
        # confirmed (the TS28's monkey, long1212 crash-10)
        _, asked, after = log.rpartition(DOWNLOAD_MODE_ASK)
        if asked and "Shutting down" in after:
            return "download mode (the debug menu's reboot, expected)"
        return None

    def preflight(self) -> None:
        """The card's SD codecs from another build fail every load, for hours
        (module build ID, docs/testing.md): stop before the first step"""
        play = f"play {PROBE}"
        self.sh(play)
        time.sleep(3)
        log = self.sh("log")
        idx = [i for i, ln in enumerate(log) if play in ln]
        errs = [ln for ln in log[idx[-1] if idx else -40:] if "codec load" in ln]
        self.sh("stop")
        if errs:
            raise TortureError(f'"{errs[0].strip()}": the card\'s codecs are not from this '
                               "build; install its modules (docs/testing.md)")
        self.read_msgs()        # those from before the run are not its own
        off = self.clock_offset()
        if off is not None and abs(off) > RTC_SET_S:
            self.sh("date " + time.strftime("%Y-%m-%d %H:%M:%S"))   # this PC's local time

    def after_step(self) -> list[str]:
        # a video still playing reports when it quits: quit it here, so the
        # report is this step's (random keys opened it) and not the next
        # step's (TS17 torture 2026-12-10, codecs and shuffle failed on a
        # video the step before had left playing)
        self.leave_video_player()
        problems = (self.take_messages() + self.charge_check() + self.sink_check()
                    + self.clock_check() + self.stacks.add(self.sh("mem")))
        if self.card_deleted:
            self.restore_card_files()
        return problems

    def restore_card_files(self) -> None:
        """The run's files in card_dir again, and a boot: random keys in
        Files can delete them (TS28 night1215 638: "Delete? /ts28test" was
        confirmed, and every later step that played the tone or loaded a
        settings file failed or ran without it)"""
        what, self.card_deleted = self.card_deleted, ""
        self.note(f'"{what}": the run\'s files put back')
        with self.lock_released():
            self.put_card_files(tone=True)
        self.boot()

    def clock_offset(self) -> float | None:
        """The player's clock (`date`) less this PC's local time, s; None
        without a clock"""
        t0 = time.time()
        lines = self.sh("date")
        t1 = time.time()
        m = next((m for x in lines if (m := DATE_LINE.search(x))), None)
        if m is None:
            return None
        player = calendar.timegm((*(int(g) for g in m.groups()), 0, 0, 0))
        local = (t0 + t1) / 2
        return player - (local + time.localtime(local).tm_gmtoff)

    def clock_check(self, force: bool = False) -> list[str]:
        """A clock reading every ~10 min, the first after each boot, and one
        when FORCE"""
        now = time.time()
        if not (force or self.booted or self.clock.due(now)):
            return []
        off = self.clock_offset()
        if off is None:
            return []
        booted, self.booted = self.booted, False
        problem = self.clock.add(now, off, booted)
        return [problem] if problem else []

    def sink_check(self) -> list[str]:
        """The output on Bluetooth with no device linked: a scenario forced
        the sink (`bt stack sink bt`) and its device never came or left, and
        every later play would sit at 0 (TS17 torture 9 steps 34-35, after
        bt-headset). The output goes back to the built-in one."""
        if not self.pc:
            return []
        for wait in (0, BT_SETTLE_S):       # a link loss's routing may be under way
            time.sleep(wait)
            bt = parse_bt_status(self.sh("bt stack status"))
            if bt is None or bt.sink != SINK_BT or bt.addr is not None:
                return []
        self.sh("bt stack sink builtin")
        return ["output left on Bluetooth with no device linked (set back to the built-in one)"]

    def busy(self, h: Health) -> str | None:
        return "a database build" if h.num("db") else None

    def settled(self, h: Health) -> bool:
        return (h.num("audio") == 0 and h.text("plugin") == "-" and h.num("db") == 0
                and h.num("act") == ACT_MAINMENU)

    def report_lines(self) -> list[str]:
        lines = ["", self.decodes.line()]
        if self.on_meter:
            lines.append(f"On the FNB58 (USB port {self.on_meter}): usb and bt-disturb's "
                         "USB cycle left out")
        if self.bt_held_off:
            lines.append("bt-* steps left out: the run's --set bluetooth=off")
        if self.radio_to:
            lines.append(f"Bumble steps left out: this PC's adapter is leased to {self.radio_to}")
        if video := self.videos.line():
            lines.append(video)
        if clock := self.clock.line():
            lines.append(clock)
        if stacks := self.stacks.line():
            lines.append(stacks)
        if self.linein_db:
            lines.append(f"Line In tone: {min(self.linein_db):.1f}..{max(self.linein_db):.1f} "
                         f"dBFS over {len(self.linein_db)} steps")
        if self.battery:
            lines.append("Battery (mV, %, charging): " + ", ".join(
                f"{time.strftime('%H:%M', time.localtime(t))} {mv} {lv} {int(c)}"
                for t, mv, lv, c in self.battery[-12:]))
        if self.messages:
            lines += ["", f"Messages lost unread: {self.msgs_lost}", "",
                      "| messages seen | times |", "|---|---|"]
            lines += [f"| {k} {t} | {n} |" for (k, t), n in self.messages.most_common()]
        return lines

    def wrap_up(self) -> None:
        self.sh("stop")
        self.sh(f"cfg {self.card_path('t_default.cfg')}")     # the default look and timeouts
        self.sh(f"cfg {self.card_path('t_wake.cfg')}")
        if self.bt_card not in (None, "on"):    # saved; the radio stays on until a boot
            self.sh(f"set bluetooth: {self.bt_card}")

    # ---- what a player's build may have (its features)

    def gate_on(self) -> bool:
        """Whether the LCD controller's clock runs (off while the panel
        sleeps): players that declare LCD_GATE read it"""
        raise TortureError(f"{self.target.name}: no LCD clock gate read")

    def cold_return_s(self) -> int | None:
        """How long the image runs after a boot without a host config (the
        boot chain's, after an alarm's wake) before it returns to the host:
        0 never, None not known"""
        return None

    def amp_on(self) -> bool:
        """Whether the speaker's amplifier is enabled: players that declare
        AMP read its enable"""
        raise TortureError(f"{self.target.name}: no speaker amplifier read")

    def fm_tune(self, khz: int | None) -> None:
        """The tuner on at KHZ (None: off) without the radio screen, for a
        recording of the FM input: players that declare FM_TUNE (the shared
        shell tunes only through the screen, `radio`)"""
        raise TortureError(f"{self.target.name}: no tuning without the radio screen")

    def bt_link_table(self) -> list[str]:
        """The BD_ADDRs in use in the controller's link table, where the
        player can read it (a refused page leaves its entry stale)"""
        return []

    def bt_fail_details(self) -> list[str]:
        """The player's own traces of a failed connect, for bt_fail_log"""
        return []

    # ---- what every step is checked for

    def read_msgs(self) -> list[tuple[str, str]]:
        """The messages since the last read"""
        nxt, msgs = parse_msgs(self.sh(f"msgs {self.msg_next - 1}"))
        if nxt is not None and nxt < self.msg_next:     # numbered from 1 again: a reboot
            self.msg_next = 1
            nxt, msgs = parse_msgs(self.sh("msgs 0"))
        if nxt is None:
            return []                   # a build without `msgs`
        self.msg_next = nxt
        if msgs:
            self.last_msg = msgs[-1][1]
        return msgs

    def msgs(self) -> list[tuple[str, str]]:
        """The step's messages so far, for a scenario (after_step still judges them)"""
        self.pending += self.read_msgs()
        return self.pending

    def heap_refused(self) -> bool:
        """A screen refused for want of heap this step: its splash (any
        case: the T28M's says "Not enough memory to record") is then one
        the step may show. With no message this step, the last one before
        it as well: the firmware drops a splash that repeats the last
        message (dev_splash(), for progress splashes), so a refusal again
        shows none (t28m-d-night1 recui 244 after 243)."""
        msgs = self.msgs()
        if any(HEAP_REFUSED.search(text) for _, text in msgs):
            self.step_expected.append(HEAP_REFUSED)
            return True
        return not msgs and bool(HEAP_REFUSED.search(self.last_msg))

    def take_messages(self) -> list[str]:
        msgs, self.pending = self.pending + self.read_msgs(), []
        bad: list[str] = []
        for kind, text in msgs:
            if kind == "decode":
                bad += filter(None, [self.decodes.add(text)])
            elif kind == "video":
                bad += filter(None, [self.videos.add(text)])
            elif kind == "lost":
                self.msgs_lost += int(text)
            else:
                self.messages[(kind, text)] += 1
                if text.startswith("Deleting") and self.card_dir in text:
                    self.card_deleted = text
        bad += message_problems(msgs, self.expected_msgs.get(self.step.name),
                                SHARED_EXPECTED_MSGS.get(self.step.name), *self.step_expected)
        self.step_expected = []
        return [f"messages: {'; '.join(bad)[:300]}"] if bad else []

    def charge_check(self) -> list[str]:
        """A battery reading every ~10 min for the report; with a charge
        limit, the charger stays off above it"""
        b = parse_battery(self.sh("bat"))
        if b is None:
            return []
        mv, level, charging = b
        if not self.battery or time.time() - self.battery[-1][0] > 600:
            self.battery.append((time.time(), mv, level, charging))
        if self.charge_limit is not None and charging and level > self.charge_limit:
            return [f"charging at {level}% ({mv} mV), limit {self.charge_limit}%"]
        return []

    # ---- playback

    def playing(self) -> Status:
        return parse_status(self.sh("status"))

    def expect_playing(self, path: str | None = None, marker: str | None = None) -> bool:
        """Fails the step unless playback progresses (playing, 1.5 s played
        over 3 s), on PATH if given (not skipped), with no codec error
        logged after the line holding MARKER"""
        s1 = self.playing()
        time.sleep(3)
        s2 = self.playing()
        bad = []
        # a single track that ends between the two reads stopped normally
        # (YP3 gate torture step 898: 16.9 s of a 20 s file, then stopped)
        ended = (s1.audio == AUDIO_PLAYING and s1.length and s2.audio == 0
                 and s1.length - s1.elapsed <= 3500)
        if (not ended and s2.audio == AUDIO_PLAYING and s2.path != s1.path
                and progress_ms(s1, s2) < 1500):
            # a track change can take a moment (a codec that needs another
            # buffer layout): one more look before it counts as stuck
            time.sleep(3)
            s3 = self.playing()
            if s3.audio == AUDIO_PLAYING and s3.path == s2.path and s3.elapsed >= 1500:
                self.note(f"track change to {s2.path} slow: "
                          f"{s1.elapsed}/{s1.length} -> {s2.elapsed} in 3 s")
                s1, s2 = s2, s3
        if ended:
            pass
        elif s2.audio != AUDIO_PLAYING or progress_ms(s1, s2) < 1500:
            bad.append(f"not progressing (audio {s1.audio}->{s2.audio}, elapsed "
                       f"{s1.elapsed}->{s2.elapsed})")
        if path and s2.path != path and not ended:
            bad.append(f"playing {s2.path}, not {path}")
        if errs := self.codec_errors(marker):
            bad.append("codec error: " + errs[0][:100])
        if bad:
            self.fail("; ".join(bad))
        return not bad

    def codec_errors(self, marker: str | None = None) -> list[str]:
        """The log's codec errors (CODEC_ERRORS); with MARKER, those after the
        last line holding it (the last 40 lines if none does)"""
        log = self.sh("log")
        if marker:
            idx = [i for i, ln in enumerate(log) if marker in ln]
            log = log[idx[-1]:] if idx else log[-40:]
        return [ln for ln in log if CODEC_ERRORS.search(ln)]

    def known_limit(self, name: str) -> bool:
        """The /codectest file NAME is one the player is known too slow for,
        or over its limit (slow_codecs)"""
        return name.startswith(self.slow_codecs)

    def codec_files(self, limits: bool = False) -> list[str]:
        """The /codectest files Rockbox plays; LIMITS: the known limits too"""
        return [f for f in ls_entries(self.sh(f"ls {CODECTEST}"))
                if CODEC_EXT.search(f) and (limits or not self.known_limit(f))]

    def pick_codec_file(self) -> str | None:
        files = self.codec_files()
        if not files:
            self.fail(f"no test files in {CODECTEST}")
            return None
        return self.rng.choice(files)

    def wait_within(self, wait: float) -> float:
        """WAIT, or less so a playing check (3 s) ends before the track does
        (some test files are 12 s): what is left of it, not its length (a
        status read ~1 s in left a 20 s file 0.2 s short)"""
        s = self.playing()
        return max(1, min(wait, (s.length - s.elapsed) / 1000 - 5)) if s.length else wait

    def library_track(self, album: bool = False) -> str | None:
        """A random track of the music library (artist/album folders, the
        stress set too): a random walk LIBRARY_DEPTH folders deep that backs
        out of folders without one (a stock card's Picture/, Video/, ...),
        in at most LIBRARY_LS listings; ALBUM: never one of the songs at the
        card's root"""
        not_library = ("codectest", self.card_dir.strip("/"))   # and torture*: the fs scenario's
        listings = LIBRARY_LS

        def walk(path: str, depth: int) -> str | None:
            nonlocal listings
            listings -= 1
            entries = ls_entries(self.sh(f"ls {path or '/'}"))
            songs = [e for e in entries if re.search(r"\.(mp3|flac)$", e, re.I)]
            if songs and (path or not album):
                return f"{path}/{self.rng.choice(songs)}"
            dirs = [e.rstrip("/") for e in entries if e.endswith("/") and not e.startswith(".")
                    and e.rstrip("/") not in not_library and not e.startswith("torture")]
            self.rng.shuffle(dirs)
            for d in dirs if depth < LIBRARY_DEPTH else ():
                if listings == 0:
                    break
                if track := walk(f"{path}/{d}", depth + 1):
                    return track
            return None

        return walk("", 1)

    def music(self) -> None:
        """A library track playing under a UI scenario, so health catches the
        hitches the UI causes. Not under a plugin the last step's keys left
        open: one holding the audio buffer (an image the monkey opened) made
        the shell's play panic (audio_reset_buffer(): OOM!). The music must
        outlast the step by MUSIC_LEFT_MS, or it stops under it: a track left
        playing nearer its end is started over (TS28 long1212 homedeep 405:
        20 ms left, Now Playing gone before its menu key), and a track
        shorter than that gives way to another, in MUSIC_TRIES (next10
        pullswipe 72: /lr.mp3, 30 s, ended as the pull came)."""
        self.ready_to_play()
        for _ in range(MUSIC_TRIES):
            h = self.health()
            elapsed, length = h.pair("elapsed")
            if h.num("audio") == AUDIO_PLAYING and length - elapsed >= MUSIC_LEFT_MS:
                return
            if not (track := self.library_track()):
                return
            self.sh(f"play {track}")
            time.sleep(2)

    # ---- screens and keys

    def in_plugin(self) -> bool:
        """A plugin runs (one `run` started, or one opened from the menus):
        it holds the module arena, so codec loads fail meanwhile"""
        h = self.health()
        return h.text("plugin") != "-" or h.num("act") == ACT_PLUGIN

    def wait_in_plugin(self, seconds: float = PLUGIN_OPEN_S) -> bool:
        """A plugin opened by keys runs within SECONDS"""
        end = time.monotonic() + seconds
        while not self.in_plugin():
            if time.monotonic() >= end:
                return False
            time.sleep(0.5)
        return True

    def plugin_keys(self, tokens: list[str]) -> bool:
        """Keys for a plugin, one at a time while it runs: once it quits (a
        Back, an exit chord, a dismissed "Unsupported format" screen) the
        rest would work the menus instead (Up, Select: the empty Shortcuts
        menu's "No files" splash). False once it has quit."""
        for k in tokens:
            if not self.in_plugin():
                return False
            self.keys(k)
        return True

    def close_plugin(self) -> bool:
        """Out of any running plugin; False if no exit worked. The exits
        twice: one can move the plugin to a screen an earlier one leaves
        (random keys left an Arduboy game in its Settings, where the pause
        exits only picked options; a later exit's Select resumed the game,
        which the pause exit then left: TS17 sweep, amazeab, ardubloxx). The
        Video Player's own exit first, when it runs; a touch player's own
        (touch_exits) last."""
        if self.leave_video_player():
            return True
        for script in [*PLUGIN_EXITS, *self.touch_exits] * 2:
            if not self.plugin_keys(script.split()):
                return True
        return not self.in_plugin()

    def leave_video_player(self) -> bool:
        """Out of the Video Player by its own exit (VIDEO_EXIT), when it
        runs: whether it quit"""
        if self.health().text("plugin") != PurePosixPath(VIDEO_PLAYER).name:
            return False
        # twice: a video that ends meanwhile can undo one pass
        return any(not self.plugin_keys(VIDEO_EXIT.split()) for _ in range(2))

    def ready_to_play(self) -> None:
        """Before a playback check: a plugin left open, or the recording or
        radio screen (they hold the audio: a play does nothing), would fail
        it for the wrong reason. Boot again if a plugin will not close (one
        the random keys opened from the menus, that no exit leaves: a keymap
        bug); Home leaves those screens (random keys reach them, and Left
        there is the gain)."""
        if not self.close_plugin():
            h = self.health()
            self.fail(f"plugin {h.text('plugin')} (activity {h.num('act')}) did not exit: "
                      f"booted again ({self.screen('plugin')})")
            self.boot()
        elif self.health().num("act") in (ACT_RECORDING, ACT_FM):
            self.home()

    def run_plugin(self, path: str) -> None:
        """PATH started by the shell, out of a plugin the last step's keys
        left open first: `run` starts nothing over a running plugin, which
        then passes for PATH (TS17 torture 2026-12-11 step 468: the text
        viewer, open on a settings.txt, taken for RockGPT)"""
        self.ready_to_play()
        self.sh(f"run {path}")

    @contextmanager
    def wired(self) -> Generator[None]:
        """Playback stopped and the output on the player's own (wired) sink
        for the block, then back on Bluetooth if it was there"""
        self.ready_to_play()
        self.sh("stop")                 # a sink switch under a playing track underruns
        bt = parse_bt_status(self.sh("bt stack status"))
        if bt is not None and bt.status == BT_ON and self.pc and not self.bt_off:
            # after a boot (ready_to_play's): the auto-connect's audio link would
            # take the output mid-tone
            _, took = self.bt_wait(lambda s: s.status >= BT_CONNECTED, BT_CONNECT_S)
            if took is not None:
                time.sleep(BT_SETTLE_S)
                bt = parse_bt_status(self.sh("bt stack status"))
        to_bt = bt is not None and bt.sink == SINK_BT
        if to_bt:
            self.sh("bt stack sink builtin")
        yield
        self.sh("stop")
        if to_bt:
            self.sh("bt stack sink bt")

    def play_tone(self, vol: int) -> TonePlay | None:
        """The tone file at VOL dB (inside wired()), its loud part as Line In
        heard it; None, the failure recorded, when it did not start"""
        self.sh(f"vol {vol}")           # skips, monkey and AVRCP move it
        since = datetime.now(UTC)
        self.sh(f"play {self.tone}")
        time.sleep(1.5)
        s0, t1 = self.playing(), time.monotonic()
        if s0.path != self.tone:
            self.sh("stop")
            self.fail(f"the tone did not start (audio {s0.audio}, playing {s0.path})")
            return None
        # its -15 dBFS part lasts 10 s; no shell traffic meanwhile (long replies
        # slip DAC samples)
        time.sleep(10.5)
        s1 = self.playing()
        advance = f"playback advanced {(s1.elapsed - s0.elapsed) / 1000:.1f} s in " \
                  f"{time.monotonic() - t1:.1f} s"
        sink = parse_bt_status(self.sh("bt stack status"))
        until = datetime.now(UTC)
        time.sleep(linein.LAG_S + 1.5)  # the capture publishes each second after it
        tc = linein.tone_check(linein.directory(self.target.ws), since, until, need=5, span=8)
        self.sh("stop")
        onset = None if not tc.tone else (tc.tone[0].second.published - since
                                          - timedelta(seconds=linein.LAG_S)).total_seconds()
        return TonePlay(tc, advance, onset, None if sink is None else sink.sink)

    def ui_idle(self, limit: float = 90) -> None:
        """Waits while the UI thread misses its 10 s ping (e.g. a free-space
        rescan, ~35 s on a 32 GB card): keys meanwhile are lost. Still busy
        after LIMIT: where every thread waits (`threads`) into the step's
        output, as the hang that it is (TS28 night1215 553: the MPEG player
        held the UI 5.5 min, and nothing said where)"""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if self.health().num("ui_age") <= 10:
                return
            time.sleep(1)
        self.sh("threads")

    def home(self) -> bool:
        """Home (Up+Left) twice: the main menu, with its first item selected
        (dev builds: HAVE_HOME_SELECTS_FIRST_ITEM). Screens that ignore Home
        get Back presses and plugin exits first, each followed by Home alone
        again: where they leave a menu or a yes/no, the next keys' Select
        would open an item (TS28 long1 371: Backs out of a plugin left its
        "Save Changes?", whose answer reached Database's Import
        Modifications). The Video Player gets its own exit first: those
        exits wander in its menu (TS17 torture ac-t1 step 263: random keys
        in Files opened a video). If nothing works, boot again and return
        False."""
        self.leave_video_player()
        for first in HOME_FIRST_KEYS:
            for keys in (first, "") if first else ("",):
                self.ui_idle()
                self.keys(keys + "UL 500 UL 500")
                if self.health().num("act") == ACT_MAINMENU:
                    return True
                time.sleep(5)           # a busy UI may not have missed a ping yet
        self.boot()
        return False

    def menu(self, item: str) -> int | None:
        """A main menu item opened with real keys: the activity after"""
        if not self.home():
            return None
        index = self.main_menu.index(item)
        self.keys("D 150 " * index)
        self.select_named(str(index))
        self.keys("S 2500")
        act = self.health().num("act")
        if item == "database" and act == ACT_MAINMENU:
            self.keys("S 2500")         # out of heap while playing: "Stop playback?" yes
            act = self.health().num("act")
        return act

    def walk_to(self, path: str, last_wait: int) -> None:
        """Down and Select down a `menutree` PATH from the main menu, each
        Select on the item the path names (select_named)"""
        self.walk_onto(path)
        self.keys(f"S {last_wait}")

    def walk_onto(self, path: str) -> None:
        """walk_to but the last Select: PATH's item selected in its list"""
        steps = path.split(".")
        for i, k in enumerate(steps):
            if i:
                self.keys("S 1500")
            self.keys("D 150 " * int(k))
            self.select_named(".".join(steps[:i + 1]))

    def select_named(self, path: str) -> None:
        """The item at menu tree PATH selected (its last level's index), and
        it must read as the tree names it. The tree leaves out what a menu
        callback hides from the shell's context (File View shows only once
        Settings is the activity), so a list can hold more items than it
        has: then Down through the list until the name is selected. A name
        not in the list (a stale tree: an item whose text changed) gets a
        note and the index."""
        index = int(path.rpartition(".")[2])
        node = next((n for n in self.menu_tree() if n.path == path), None)
        name, kind = (node.name[:SEL_ITEM_MAX], node.kind) if node else ("", "")
        s = self.select_at(index)
        if s is None or not name or self.down_to(s, name, kind):
            return
        self.note(f"menu walk: {name!r} (menu tree {path}) is not in the list: by index")
        self.select_at(index)

    def down_to(self, s: Sel, name: str, kind: str = "") -> bool:
        """Down through the list S (on screen) until NAME is selected, a lap
        and more (a dropped press); False if it isn't there. A build
        without `sel` is trusted."""
        if same_item(s.item, name, kind):
            return True
        for _ in range(s.count + SEL_TRIES):
            self.keys("D 150")
            if (at := self.selection()) is None or same_item(at.item, name, kind):
                return True
        return False

    def select_at(self, index: int) -> Sel | None:
        """Down or Up until the list on screen has item INDEX selected: the
        UI loses a press while it has not taken the last key
        (button_queue_try_post() posts one only into an empty queue), and a
        busy UI is that slow. A build without `sel` is trusted blind. The
        list as last read."""
        s = None
        for _ in range(SEL_TRIES):
            s = self.selection()
            if s is None or s.index == index:
                return s
            self.keys(("D 150 " if s.index < index else "U 150 ") * abs(index - s.index))
        return s

    def selection(self) -> Sel | None:
        """The list on screen once `sel` stops changing (the UI has drawn the
        keys it took); None on a build without `sel`"""
        s = parse_sel(self.sh("sel"))
        for _ in range(SEL_READS):
            if s is None:
                return None
            time.sleep(SEL_SETTLE_S)
            again = parse_sel(self.sh("sel"))
            if again == s:
                break
            s = again
        return s

    def screen(self, what: str) -> str:
        """The screen kept beside the step: its file's name, or why not"""
        png = self.step_file(what, ".png")
        try:
            im, _ = screenshot(lambda line: self.reply(line, 60), self.target.lcd)
        except ArbError as e:
            return f"no screenshot: {e}"
        fb.scaled(im).save(png)
        return png.name

    def panel(self, what: str) -> str:
        """A webcam photo of the panel kept beside the step (the running
        publisher's next whole frame): its file's name, or why not. What the
        panel shows can differ from the framebuffer `screen` reads."""
        png = self.step_file(what, ".png")
        try:
            png.write_bytes(webcam.fresh_frame(webcam.Settings.of(self.target.ws).latest))
        except (OSError, webcam.ControlError) as e:
            return f"no photo: {e}"
        return png.name

    def menu_fail(self, problem: str) -> None:
        """A main menu entry that did not open"""
        self.fail(f"{problem} ({self.screen('menu')})")

    def menu_tree(self) -> list[MenuNode]:
        """The dev `menutree` dump, once per boot"""
        if self.tree is None:
            self.tree = parse_menutree(self.sh("menutree", timeout=60))
        return self.tree

    def main_menu_check(self) -> None:
        """After random keys: they reach Settings > Main Menu (and its plugin,
        a plugins step's pick), which hide or move the main menu's items, and
        the card keeps that until the next boot's t_default.cfg; the walks by
        index failed after it (TS28 night1215 437, 438: a monkey step hid
        Recording and FM Radio). Items other than the boot's get the default
        order again (t_menu.cfg) and a note. The list on screen is built on
        entering the main menu, so the load is from its first item (any
        screen but the main menu), then Home."""
        if self.tree is None:
            self.menu_tree()            # no walk since the boot: the reference is now
            return
        now = [n.name for n in parse_menutree(self.sh("menutree", timeout=60))
               if "." not in n.path]
        booted = [n.name for n in self.tree if "." not in n.path]
        if now == booted:
            return
        self.note(f"the main menu had {len(now)} items ({', '.join(now)}): "
                  f"back to its default order")
        if not self.home():
            return                      # booted again: t_default.cfg did it
        self.keys("S 2500")
        self.sh(f"cfg {self.card_path('t_menu.cfg')}")
        if self.home() and (s := self.selection()) and s.count != len(booted):
            self.fail(f"the main menu has {s.count} items after t_menu.cfg, not {len(booted)}")

    def usbcycle(self) -> None:
        """A simulated unplug and replug: the shell must come back"""
        with suppress(Lost):
            self.reply("usbcycle", 10)          # the reply is usually lost
        time.sleep(15)
        end = usbport.Deadline(time.monotonic() + USBCYCLE_BACK_S, self.target.usb_port)
        while True:
            if self.shell_up():
                with suppress(Lost):
                    self.reply("uptime", 10)
                    return
            if end.passed():
                break
            time.sleep(3)
        raise Lost("shell did not come back after usbcycle"
                   + (" (Rockbox is in USB mass storage mode)"
                      if mass_storage_up(self.shell.vid, self.shell.pid, self.shell.usb_port())
                      else ""))

    @contextmanager
    def usb_disk(self) -> Generator[Path]:
        """The card mounted on this PC while the build runs (`usbstorage`):
        USB mass storage through the player's USB screen, as a cable plugged
        in in that mode would give it; on exit unmounted, the session ended
        as an unplug ends it (nothing else does) and the shell back. The
        card by `card_uuid`, else by the build's USB IDs. ArbError if the
        shell refuses or the card never shows up; Lost if the shell never
        comes back."""
        t = self.target
        uuid = t.conf.string("card_uuid", "") or None
        if card.find(uuid, t.usb_product, port=t.usb_port):
            raise card.CardError("the card is on this PC already: unmount or unplug it first")
        if not self.reply(f"usbstorage {USBSTORAGE_S}", 10).ok:
            raise ArbError("usbstorage refused: a session on already?")
        try:
            dev = card.wait(uuid, USBSTORAGE_CARD_S, product=t.usb_product, port=t.usb_port)
            with card.mounted(dev) as mp:
                yield mp
        finally:
            self.usb_disk_end()

    def usb_disk_end(self) -> None:
        """The `usbstorage` session ended (`usbstorage end` if the shell
        answers beside the disk, else at its time) and the shell back in
        its own mode, its session off"""
        if self.shell_up():
            with suppress(Lost):
                self.reply("usbstorage end", 10)
        end = usbport.Deadline(time.monotonic() + USBSTORAGE_S + USBCYCLE_BACK_S,
                               self.target.usb_port)
        while True:
            time.sleep(3)
            if self.shell_up():
                with suppress(Lost):
                    if "usbstorage: off" in self.sh("usbstorage", 10):
                        return
            if end.passed():
                break
        raise Lost("shell did not come back after usbstorage"
                   + (" (Rockbox is in USB mass storage mode)"
                      if mass_storage_up(self.shell.vid, self.shell.pid, self.shell.usb_port())
                      else ""))

    # ---- Bluetooth: this PC as the headset

    def bt_status(self) -> BtState:
        s = parse_bt_status(self.sh("bt stack status"))
        if s is None:
            raise Lost("no `bt stack status` line")
        return s

    def bt_up(self, s: BtState) -> bool:
        return self.pc is not None and s.status >= BT_CONNECTED and s.addr == self.pc.adapter

    def bt_wait(self, cond: Callable[[BtState], bool], secs: float) -> tuple[BtState, float | None]:
        """Polls until COND: the state, and the seconds it took (None: never)"""
        t0 = time.monotonic()
        while True:
            s = self.bt_status()
            if cond(s):
                return s, time.monotonic() - t0
            if time.monotonic() - t0 >= secs:
                return s, None
            time.sleep(1)

    def link(self) -> PcLink:
        if self.pc is None:
            raise TortureError(f"no [targets.{self.target.name}] bt_address configured")
        return self.pc

    def bt_ready(self) -> bool:
        """This PC paired in BlueZ, the player's radio on and connected to it"""
        pc = self.link()
        if self.bt_retry and time.monotonic() >= self.bt_retry:
            self.bt_off, self.bt_retry = "", 0.0
        if self.bt_off:
            return False
        if not self.bt_known:
            # a run cut short in a Bumble step leaves the adapter detached
            # from btusb and the player unknown to BlueZ: reclaim() takes
            # care of the first, the pairing below of the second. An
            # adapter that has links to other players can refuse scan
            # enable a while (Busy; the ATS2851 with three, 2026-12-15):
            # that once kept every bt-* step of an 11 h run skipped
            if not pc.reclaim():
                self.bt_off = (f"this PC's adapter did not answer (bluetoothctl discoverable "
                               f"on): tried again in {BT_RETRY_S // 60} min"
                               if "Controller" in pc.ctl("show") else
                               f"BlueZ has no adapter (bluetoothctl show): tried again in "
                               f"{BT_RETRY_S // 60} min")
                self.bt_retry = time.monotonic() + BT_RETRY_S
                return False
            pc.find()
            if not any("bt stack: status" in ln for ln in self.sh("bt stack status")):
                self.bt_off = "no Bluetooth in this build"
                return False
            self.bt_known = True
        if not pc.powered():
            if not pc.power(True):
                self.pc_stuck("setup")
                return False
            time.sleep(2)
        if self.bt_status().status == BT_OFF:
            self.bt_toggle()
        s = self.bt_status()
        if self.bt_up(s):
            return True
        if s.status == BT_OFF:
            self.fail("bt setup: power on from the menu failed")
            return False
        # not paired: the crawl reaches Forget, bt-headset and bt-hid forget
        # this PC on both sides
        paired = self.bt_paired()
        # the player kept this PC's key but BlueZ forgot the player (a run cut
        # short in a Bumble step): no connect gets through, straight to both
        # keys gone
        stale = paired and not pc.find()
        with self.pairing(not paired and not stale):
            for by_pc in () if stale else (False, True):
                # the player's link or page to another device (auto-connect
                # takes the most recent one), or its own page of the PC,
                # would keep the next try from getting through
                if self.bt_status().addr and (by_pc or s.addr != pc.adapter):
                    self.sh("bt stack disconnect")
                    self.bt_wait(lambda st: st.addr is None, 8)     # page timeout 5.12 s
                if self.bt_reconnect("setup", by_pc, quiet=True) is not None:
                    if by_pc:
                        self.note(f"the player's connect failed (linked to "
                                  f"{s.addr or 'nothing'}); the PC's worked")
                    return True
        # the player forgot this PC while BlueZ kept its key, or the player's
        # key is another device's with this address (a Bumble peer's, if its
        # step was cut short): both keys go
        if paired:
            self.sh(f"bt stack forget {pc.adapter}")
        pc.remove()
        if self.bt_status().addr:       # BlueZ paged with its old key: unpaired, idle
            self.sh("bt stack disconnect")
            self.bt_wait(lambda st: st.addr is None, 8)
        with self.pairing(True):
            if self.bt_reconnect("setup", quiet=True) is not None:
                self.note("paired again only after removing "
                          + ("both keys" if paired else "BlueZ's old key"))
                return True
        # a page the controller refused right after a lost link (0405 0c)
        # keeps its link entry: later pages to that address fail 0b and the
        # peer's are detached (0x22) until Bluetooth goes off and on
        refused = any("command 0405 failed: 0b" in ln for ln in self.sh("log"))
        self.bt_fail_log("setup")
        s = self.bt_status()
        stale = self.bt_link_table() if refused and s.addr is None else []
        if stale and not self.bt_recovering:
            self.fail(f"bt setup: pages refused (0405 0b), link table holds "
                      f"{', '.join(stale)} with no link: Bluetooth off and on")
            self.bt_recovering = True
            try:
                if self.bt_toggle() and self.bt_toggle():
                    return self.bt_ready()
            finally:
                self.bt_recovering = False
            return False
        if not self.bt_recovering:
            # this PC's adapter may be the one at fault: a USB reset, once
            self.bt_recovering = True
            try:
                if not pc.usb_reset():
                    self.fail("bt setup: BlueZ did not get this PC's adapter back after a USB "
                              "reset: bt off for this run")
                    self.bt_off = "BlueZ lost this PC's adapter"
                    return False
                if self.bt_ready():         # a failure there is recorded there
                    self.note("this PC's adapter needed a USB reset (links came up with no "
                              "data); the player then connected")
                    return True
                return False
            finally:
                self.bt_recovering = False
        self.fail(f"bt setup: no connection from either side within {BT_CONNECT_S} s: status "
                  f"{s.status}, player linked to {s.addr or 'nothing'}, paired "
                  f"{self.bt_paired()}, PC sees {'connected' if pc.connected() else 'no link'}")
        return False

    def bt_paired(self) -> bool:
        """Whether the player has this PC among its paired devices"""
        return any(ln.startswith("bt paired") and self.link().adapter in ln
                   for ln in self.sh("bt stack list"))

    @contextmanager
    def pairing(self, on: bool, discoverable: bool = True) -> Generator[None]:
        """With ON, a pairing agent on this PC while the block runs (its lines
        beside the step); then the player trusted (BlueZ asks no agent
        before its profiles connect) and its D-Bus path found again"""
        if not on:
            yield
            return
        pc = self.link()
        with pc.agent(self.step_file("bt-agent", ".log"), discoverable):
            yield
        bluez.trust(pc.player)
        pc.find()

    def bt_toggle(self) -> bool:
        """Settings > Bluetooth > "Bluetooth: On/Off" with real keys (a walk
        from the main menu's first item)"""
        node = next((n for n in self.menu_tree() if re.match(r"Bluetooth: O(n|ff)$", n.name)),
                    None)
        if not node:
            self.fail("bt: no Bluetooth power item in the menu tree")
            return False
        if not self.home():
            return False
        self.walk_to(node.path, 2000)
        self.ui_idle(30)                # power-on blocks the UI (calibration: up to 6 s)
        self.home()
        return True

    def bt_fail_log(self, what: str) -> None:
        """A failed connect: the device log (with the player's connect traces),
        the player's own traces and what bluetoothctl said, beside the step"""
        out = [f"{time.strftime('%F %T')} {what}", "", "--- bluetoothctl connect",
               self.link().last_connect or "(none)", "--- sh log"]
        try:
            out += self.sh("log")
        except Lost as e:
            out.append(f"(no reply: {e})")
        out += self.bt_fail_details()
        self.step_file("bt-fail", ".txt").write_text("\n".join(out) + "\n")

    def bt_reconnect(self, what: str, by_pc: bool = False, quiet: bool = False) -> float | None:
        """A connect (the player pages, or the PC does): the seconds it took"""
        pc = self.link()
        t0 = time.monotonic()
        if by_pc:
            pc.connect()
        else:
            self.sh(f"bt stack connect {pc.adapter}")
        s, t = self.bt_wait(self.bt_up, max(1.0, BT_CONNECT_S - (time.monotonic() - t0)))
        if t is None:
            if not quiet:
                self.bt_fail_log(what)
                self.fail(f"{what}: no connection within {BT_CONNECT_S} s: status {s.status}, "
                          f"player linked to {s.addr or 'nothing'}")
            return None
        return time.monotonic() - t0

    def bt_gone(self, what: str, secs: float = 10) -> bool:
        """The link must drop; then playback pauses on the built-in output"""
        s, t = self.bt_wait(lambda st: st.status < BT_CONNECTED, secs)
        if t is None:
            self.fail(f"{what}: still connected after {secs:.0f} s: status {s.status}, "
                      f"player linked to {s.addr or 'nothing'}")
            return False
        self.bt_settled(what)
        if self.health().num("audio") == AUDIO_PLAYING:
            self.fail(f"{what}: still playing after the headset went away")
        return True

    def bt_settled(self, what: str, settle: bool = True) -> None:
        """The built-in output unless a stream is open, the setting as the
        radio, IRQ stack headroom, no device but this PC. A power-off from
        the menu routes and stores at once: no settling time then."""
        if settle:
            time.sleep(BT_SETTLE_S)
        s = self.bt_status()
        bad = []
        if s.status < BT_CONNECTED and s.sink != SINK_BUILTIN:
            bad.append(f"stuck PCM sink {s.sink} (status {s.status})")
        if s.status == BT_STREAMING and s.sink != SINK_BT:
            bad.append("streaming, but on the built-in output")
        on = next((m[1] == "on" for ln in self.sh("set bluetooth")
                   if (m := re.match(r"bluetooth: (on|off)$", ln))), None)
        if on is not None and on != (s.status != BT_OFF):
            bad.append(f"setting {'on' if on else 'off'}, radio status {s.status}")
        if s.irq * 10 > s.irq_size * 9:
            bad.append(f"IRQ stack {s.irq} of {s.irq_size} B used")
        if s.addr and s.addr != self.link().adapter:
            bad.append(f"connected to {s.addr}, not this PC")
        if bad:
            self.fail(f"{what}: {', '.join(bad)}")

    def bt_resume(self) -> None:
        """Play again (the policy pauses when a headset goes away), first
        leaving a recording or radio screen that browsing reached (torture
        17 step 75: the main menu kept its cursor on Recording)"""
        self.ready_to_play()
        audio = self.health().num("audio")
        if audio == AUDIO_PAUSED:
            self.sh("wps")
            time.sleep(1)
            self.keys("S 500")
        elif audio == 0 and (track := self.library_track()):
            self.sh(f"play {track}")
            time.sleep(2)

    def bt_streaming(self, what: str, secs: float = 6) -> bool:
        """Resumed: streaming to this PC, elapsed time moving with the clock
        (a stalled link or PCM sink stops the mixer pulling)"""
        self.bt_resume()
        s, t = self.bt_wait(lambda st: st.status == BT_STREAMING, 10)
        if t is None:
            self.fail(f"{what}: not streaming: status {s.status} sink {s.sink}")
            return False
        rate, audio = 0.0, 0
        for _ in range(2):                      # again if the track changed
            h0, t0 = self.health(), time.monotonic()
            time.sleep(secs)
            h1 = self.health()
            (e0, n0), (e1, n1) = h0.pair("elapsed"), h1.pair("elapsed")
            same = n0 == n1 and e1 >= e0
            # Across a change, the last track's rest and the new one's start:
            # stress tracks of 10-20 s changed in both (torture 30 step 138)
            moved = e1 - e0 if same else n0 - e0 + e1
            rate, audio = moved / 1000 / (time.monotonic() - t0), h1.num("audio")
            if same:
                break
        if rate < 0.8:
            self.fail(f"{what}: elapsed moved at {rate:.2f}x real time (audio {audio})")
            return False
        return True

    def bt_bitpool(self, what: str) -> None:
        """The bitpool climbs back (the log's "bt: bitpool N" at each step,
        "bt: media ... bp N" every 10 s)"""
        t0, bp = time.monotonic(), None
        while True:
            for ln in self.sh("log"):
                if m := re.search(r"bt: (?:bitpool|media \d+ pkts bp) (\d+)", ln):
                    bp = int(m[1])
            if bp is not None and bp >= BT_BITPOOL_OK:
                return
            if time.monotonic() - t0 >= BT_BITPOOL_S:
                break
            time.sleep(5)
        self.fail(f"{what}: bitpool {bp} after {BT_BITPOOL_S} s at the desk "
                  f"(want {BT_BITPOOL_OK})")

    def lend_adapter(self, what: str) -> str | None:
        """Before a Bumble peer takes this PC's adapter: the link goes and both
        sides forget their keys (the peer has this PC's address but keys of
        its own; BlueZ pages the player as soon as it has the adapter back,
        and with its old key that link hangs unpaired). None once lent; else
        the step's note, a skip while another run's links use the adapter."""
        if not self.bt_use.take(exclusive=True):
            # flock lets go of the shared hold before it tries the exclusive
            # one, so a failed conversion may have lost it: take it again. It
            # cannot wait: only the lease holder (this run) asks for it
            # exclusive, so nothing else can hold it that way
            self.bt_use.take(exclusive=False)
            return self.skip("another run's links use this PC's adapter (BlueZ)")
        pc = self.link()
        self.sh("bt stack disconnect")
        if not self.bt_gone(what):
            return what
        self.sh(f"bt stack forget {pc.adapter}")
        pc.remove()
        return None

    def take_back_adapter(self, what: str, usb_reset: bool = False) -> None:
        """After the peer: the player forgets its key, BlueZ gets the adapter
        back (with USB_RESET, after a USB reset: the peer lost it with links
        still up), the player scans, and it pairs with this PC again and
        streams"""
        pc = self.link()
        self.sh(f"bt stack forget {pc.adapter}")
        back = pc.usb_reset() if usb_reset else pc.reclaim()
        self.bt_use.take(exclusive=False)       # BlueZ's again (or lost): other runs may start
        if not back:
            self.fail(f"{what}: BlueZ did not get this PC's adapter back: bt off for this run")
            self.bt_off = "BlueZ lost this PC's adapter"
            return
        self.bt_rescan()
        if self.bt_ready():
            self.bt_streaming(what)

    def bt_rescan(self) -> None:
        """A scan by the player with this PC discoverable, to its end. The
        peer had this PC's address, and a page takes the link's class from
        the scan list: as an input device's, the player opens no AVDTP and
        BlueZ drops the idle link (every setup after a bt-hid step failed)."""
        pc = self.link()
        pc.ctl("discoverable", "on")
        try:
            self.sh("bt stack scan")
            end = time.monotonic() + BT_SCAN_S
            while time.monotonic() < end:
                time.sleep(1)
                if any("scanning 0" in ln for ln in self.sh("bt stack list")):
                    return
        finally:
            pc.ctl("discoverable", "off")

    def pc_stuck(self, what: str) -> str:
        """This PC's adapter did not reach the power state asked for: not the
        player's fault, and nothing more to test with it"""
        self.fail(f"{what}: this PC's adapter is stuck in PowerState "
                  f"{self.link().power_state} (needs a bluetoothd restart): bt off for this run")
        self.bt_off = "this PC's adapter is stuck"
        return what

    def bt_case(self, case: Callable[[RockboxTorture], str]) -> str:
        """A bt-* step: ready, music, the case; then the output settled, the
        bitpool back, health. The music repeats all step long: the end of its
        folder would stop the stream that the checks measure."""
        if not self.bt_ready():
            return self.skip(self.bt_off) if self.bt_off else "setup failed"
        self.sh("repeat 1")
        self.bt_lost = 0
        self.bt_ignore = set()
        with hcitrace.trace(self.btmon, self.step.path("-hci.btsnoop"),
                            keep=lambda: bool(self.problems)) as hci:
            if hci.error:               # said once; the run goes on without
                self.note(f"no HCI trace: {hci.error}")
                self.btmon = ""
            try:
                self.music()
                h = self.health()
                what = case(self)
                self.sh(f"vol {self.volume_db}")   # after AVRCP volume keys
                if self.bt_off:
                    return what
                self.bt_settled(what)
                if self.bt_status().status == BT_STREAMING:
                    self.bt_bitpool(what)
                # a link that vanishes stalls playback until its supervision timeout
                self.check_health(h, self.bt_ignore, allow={"stalls": self.bt_lost})
                return what
            finally:
                # back to shared after a lend cut short before its take-back (the
                # link would not go, the player was lost): a no-op otherwise
                self.bt_use.take(exclusive=False)
                self.sh("repeat 0")


def rockbox_scenario(name: str, *, area: str, weight: int, needs: Iterable[str] = ()) -> Register:
    """A scenario of every player's RockboxTorture, needing NEEDS too"""
    return scenario(name, area=area, weight=weight, needs={ROCKBOX, *needs})


# ---------------------------------------------------------------- Line In, LCD

@dataclass(frozen=True)
class TonePlay:
    """One play of the tone's loud part (RockboxTorture.play_tone)"""

    check: linein.ToneCheck
    advance: str                # playback's progress against the wall clock
    onset: float | None         # s from the play command to the first tone second
    sink: int | None            # the output sink at its end (`bt stack status`)

    @property
    def levels(self) -> list[float]:
        """The left channel's level in its whole seconds"""
        return [x.channels[0].db for x in self.check.tone[1:8]]

    @property
    def level(self) -> float | None:
        lv = sorted(self.levels)
        return lv[len(lv) // 2] if lv else None

    def problems(self) -> list[str]:
        bad = list(self.check.problems)
        if self.sink is not None and self.sink != SINK_BUILTIN:
            bad.append(f"output moved off the built-in sink (sink {self.sink})")
        if self.onset is not None and self.onset > LINEIN_ONSET_S:
            bad.append(f"the tone started {self.onset:.0f} s after the play command")
        if self.levels and max(self.levels) - min(self.levels) > LINEIN_STEADY_DB:
            bad.append(f"level moved {min(self.levels):.1f}..{max(self.levels):.1f} dBFS")
        return bad


def tone_slips(heard: list[linein.Heard], wav: Path | None = None) -> list[str]:
    """Whole-sample slips (clicks) in the 1 kHz tone over HEARD, Line In
    seconds in a row (`arb audio slips`); none checked if they are not.
    A capture that slipped is kept in WAV, as Line In's ring soon drops it."""
    seconds = [h.second for h in heard]
    if len(seconds) < SLIP_MIN_S or any(b.seq != a.seq + 1 for a, b in itertools.pairwise(seconds)):
        return []
    x, fs = load_capture(seconds)
    try:
        found = slip_finder.find(x[:, 0], fs, TONE_HZ[0])
    except (IndexError, ValueError):
        return []
    if found.events and wav is not None:
        write_wav(wav, x, fs, 24, dither=False)
    return [f"slip {v:+.2f} samples, {at:.2f} s into Line In second {seconds[0]}"
            for at, v in found.events]


def rgb565(r: int, g: int, b: int) -> tuple[int, int, int]:
    """R, G, B as an RGB565 framebuffer keeps it, read back as fb.decode does"""
    px = (r >> 3) << 11 | (g >> 2) << 5 | b >> 3
    return (px >> 11) * 255 // 31, (px >> 5 & 63) * 255 // 63, (px & 31) * 255 // 31


def dac_problems(base: dict[str, Any], r: dict[str, Any]) -> list[str]:
    """Analysis R of the audio test signal against the saved BASE of the same
    player and volume: polarity, gain, response, THD+N, noise, crosstalk"""
    out = []
    if r["polarity"] != base["polarity"]:
        out.append(f"polarity {r['polarity']}, saved {base['polarity']}")
    for i, c in enumerate("LR"):
        g, g0 = r["gain_1k"][i], base["gain_1k"][i]
        if abs(g - g0) > DAC_GAIN_DB:
            out.append(f"{c} gain {g:.2f} dB, saved {g0:.2f}")
        n, n0 = r["noise"][i]["aw"], base["noise"][i]["aw"]
        if n > n0 + DAC_WORSE_DB:
            out.append(f"{c} noise {n:.1f} dBFS(A), saved {n0:.1f}")
    lo, hi = DAC_FR_BAND
    band = [i for i, f in enumerate(r["grid"]) if lo <= f <= hi]
    for c, o in (("L", "R"), ("R", "L")):
        def curves(res: dict[str, Any], c: str = c, o: str = o) -> tuple[np.ndarray, np.ndarray]:
            sw = res["sweeps"]["12"][c]
            fr = arr(sw[c]["fr"])
            return fr - analyze.at(res, fr, 1000), arr(sw[o]["fr"]) - fr
        fr, xt = curves(r)
        fr0, xt0 = curves(base)
        dev = np.abs(fr - fr0)[band]
        if np.any(dev > DAC_FR_DB):
            i = band[int(np.nanargmax(dev))]
            out.append(f"{c} response {fr[i]:+.2f} dB at {r['grid'][i]:.0f} Hz, "
                       f"saved {fr0[i]:+.2f}")
        for f in (1000, 10000):
            x, x0 = analyze.at(r, xt, f), analyze.at(base, xt0, f)
            if x > max(x0, DAC_XT_FLOOR_DB) + DAC_WORSE_DB:
                out.append(f"crosstalk {c}->{o} {x:.0f} dB at {f} Hz, saved {x0:.0f}")
    steps = {s["dbfs_in"]: s for s in base["steps"]}
    for s in r["steps"]:
        if s["dbfs_in"] in DAC_THDN_STEPS and s["dbfs_in"] in steps:
            for c, ch, ch0 in zip("LR", s["ch"], steps[s["dbfs_in"]]["ch"], strict=True):
                if ch["thdn"] > ch0["thdn"] + DAC_WORSE_DB:
                    out.append(f"{c} THD+N {ch['thdn']:.1f} dB at {s['dbfs_in']:g} dBFS in, "
                               f"saved {ch0['thdn']:.1f}")
    return out


@rockbox_scenario("lcdfill", area="lcd", weight=2)
def lcdfill(t: RockboxTorture) -> str | None:
    """`fill R G B` with the status bar off, then the framebuffer over the
    shell (`shot`): every pixel that colour as the LCD driver keeps it; then
    the default look, and Home redraws. The UI may still redraw a part of
    the screen before the read: rows that differ are filled and read again
    at once, FILL_TRIES times"""
    colour = t.rng.choice(FILL_COLOURS)
    want = np.array(rgb565(*colour), dtype=np.uint8)
    lcd = t.target.lcd
    # from the main menu: a screen that redraws by itself (Recording's timer
    # and meters, YP3 gate torture step 380) repaints the fill at once
    t.home()
    # stopped first: the status bar is a theme setting, and applying one
    # stops playback (settings_apply_skins(), as upstream), which redraws
    # the menus over the fill (TS28 long1 262, 344: music an earlier step
    # left playing)
    t.sh("stop")
    h = t.health()
    t.sh(f"cfg {t.card_path('t_nobar.cfg')}")
    t.sh("fill {} {} {}".format(*colour))
    try:
        im, missing = screenshot(lambda line: t.reply(line, 60), lcd)
    except ArbError as e:
        t.fail(f"no framebuffer: {e}")
        return None
    px = np.asarray(im)
    bad = [y for y in range(lcd.height) if y not in set(missing) and np.any(px[y] != want)]
    first = list(bad)
    for _ in range(FILL_TRIES):
        if not bad:
            break
        t.sh("fill {} {} {}".format(*colour))
        rows: dict[int, list[bytes]] = {}
        for a, b in missing_runs(bad):
            parse_rows(t.reply(f"shot {a} {b}", 60).lines, rows)
        one = dataclasses.replace(lcd, height=1)
        bad = [y for y in bad if not any(
            len(r) == 2 * lcd.width
            and not np.any(np.asarray(fb.decode(r, one, big_endian=True)) != want)
            for r in rows.get(y, []))]
    if missing:
        t.note(f"{len(missing)} rows not read")
    if bad:
        png = t.step_file("fill", ".png")
        fb.scaled(im).save(png)
        # the panel just after one more: the fill's colour there and not in
        # the framebuffer read is the shell's view, the read's picture there
        # a UI that draws over it
        t.sh("fill {} {} {}".format(*colour))
        t.fail(f"rows {missing_runs(bad)} not {colour} after {FILL_TRIES + 1} fills ({png.name}; "
               f"the panel after another: {t.panel('panel')})")
    elif first:
        t.note(f"rows {missing_runs(first)} redrawn by the UI before the first read")
    t.sh(f"cfg {t.card_path('t_default.cfg')}")
    t.home()
    t.check_health(h)
    return f"fill {colour}"


@rockbox_scenario("rtc", area="rtc", weight=1)
def rtc(t: RockboxTorture) -> str | None:
    """The player's clock (`date`) read twice RTC_RATE_S apart counts the
    seconds this PC does: a wrong oscillator rate shows within minutes
    (ClockWatch follows slow drift over a whole run)"""
    a, t0 = t.clock_offset(), time.monotonic()
    if a is None:
        return t.skip("no clock (`date`)")
    time.sleep(RTC_RATE_S)
    b, secs = t.clock_offset(), time.monotonic() - t0
    if b is None:
        t.fail("`date` stopped answering")
        return None
    gained = b - a
    if abs(gained) > RTC_RATE_SLACK_S:
        t.fail(f"the clock gained {gained:+.0f} s in {secs:.0f} s ({gained / secs:+.0%})")
    return f"{gained:+.0f} s in {secs:.0f} s"


@rockbox_scenario("hang", area="boot", weight=1)
def hang(t: RockboxTorture) -> str | None:
    """`hang` (half the time with IRQs off): the shell's thread spins until
    the recovery watchdog sends the player back to the host by itself, and
    the log it leaves names the hang. A failsafe build powers off instead
    (release.failsafe): the alarm, set first, wakes it into a cold boot that
    comes back by itself, its log naming the alarm's wake"""
    cmd = "hang irq" if t.rng.random() < 0.5 else "hang"
    if FAILSAFE not in t.features:
        t.expect_return("spinning", f"{cmd}: back by the watchdog (expected)")
        t.sh(cmd, timeout=HANG_WAIT_S)
        t.fail(f"`{cmd}` answered: the shell did not spin")
        return cmd
    if ALARM_WAKE not in t.features or not t.cold_return_s():
        return t.skip("the build powers off on a hang, and nothing would wake it")
    t.sh(f"alarm {FAILSAFE_ALARM_MIN}")
    t.expect_return(ALARM_WOKE, f"{cmd}: powered off, woken by the alarm (expected)")
    try:
        t.sh(cmd, timeout=HANG_WAIT_S)
    except Lost:
        t.wait_host(FAILSAFE_ALARM_MIN * 60 + WAKE_BACK_S)
        raise
    t.fail(f"`{cmd}` answered: the shell did not spin")
    return f"{cmd}, failsafe"


@rockbox_scenario("wake", area="power", weight=1, needs={ALARM_WAKE})
def wake(t: RockboxTorture) -> str | None:
    """A real power-off (dryoff 0) with the wake-up alarm WAKE_ALARM_MIN
    minutes on: the alarm wakes the player into a cold boot, which comes back
    to the host by itself (the image's return without a host config) with a
    log that names the alarm's wake. The clock's reading after the next boot
    holds its offset to this PC's through it all (ClockWatch); every step's
    prepare() makes a menu power-off a return again. Only for an image that
    comes back from a cold boot: one that stays on has no way back without a
    hand."""
    back = t.cold_return_s()
    if not back:
        return t.skip("the image stays on after a cold boot (no return without a host "
                      "config): nothing would bring it back")
    # the clock read just before: a set since the last reading (random keys
    # in Time & Date) would pass for the power-off moving it (TS17 laptop
    # night 1211 step 846)
    for problem in t.clock_check(force=True):
        t.fail(problem)
    t.sh("dryoff 0")
    t.sh(f"alarm {WAKE_ALARM_MIN}")
    t.expect_return("alarm woke 1", "power-off, woken by the alarm (expected)")
    t.sh("poweroff")
    end = time.monotonic() + WAKE_OFF_S
    try:
        while time.monotonic() < end:
            time.sleep(5)
            t.sh("uptime")
    except Lost:
        t.wait_host(WAKE_BACK_S)        # the alarm, then the cold boot's return
        raise
    t.fail(f"still on {WAKE_OFF_S} s after `poweroff`")
    return f"alarm {WAKE_ALARM_MIN}, poweroff; the cold boot returns after {back} s"


@rockbox_scenario("dac", area="audio", weight=1)
def dac(t: RockboxTorture) -> str | None:
    """The audio test signal (`arb audio signal`) at the volume of a saved
    analysis of this player, on this bench ([targets.NAME.dac]), analysed
    off Line In and held against it (dac_problems)"""
    conf = t.target.ws.section("targets", t.target.name, "dac")
    if not conf.data:
        return t.skip(f"no [targets.{t.target.name}.dac] (signal, timeline, baseline, volume)")
    directory = linein.directory(t.target.ws)
    if not linein.running(directory):
        return t.skip("no Line In capture running (arb linein serve)")
    tl = signal.load_timeline(conf.path("timeline"))
    base = json.loads(conf.path("baseline").read_text())
    path, vol = conf.string("signal"), conf.integer("volume")
    h = t.health()
    # a sound from elsewhere on the bench can reach the capture (YP3 gate
    # torture step 504: an 800 Hz tone in the silence, crosstalk +34 dB):
    # a failed analysis gets one more capture, and fails only if that does
    for attempt in (1, 2):
        with t.wired():
            t.sh(f"vol {vol}")
            since = datetime.now(UTC)
            t.sh(f"play {path}")
            time.sleep(3)
            if (s0 := t.playing()).path != path:
                t.fail(f"the signal did not start (audio {s0.audio}, playing {s0.path})")
                return None
            time.sleep(tl.total)            # no shell traffic meanwhile
            until = datetime.now(UTC)
            time.sleep(linein.LAG_S + 1.5)
        lag = timedelta(seconds=linein.LAG_S)
        x, fs = load_capture(linein.between(linein.history(directory), since + lag, until + lag))
        try:
            r = analyze.analyse(x, fs, tl, t.step.name)
        except (IndexError, ValueError, KeyError) as e:
            t.fail(f"no analysis of the capture: {e!r}")
            return None
        t.step_file("result" if attempt == 1 else "result2", ".json").write_text(json.dumps(r))
        t.transcript += ["", analyze.report(r)]
        bad = dac_problems(base, r)
        if not bad:
            break
        if attempt == 1:
            t.note("dac: capture 1 off the saved analysis (" + "; ".join(bad[:2]) +
                   "): once more")
    if bad:
        t.fail("; ".join(bad[:5]) + (f" (+{len(bad) - 5})" if len(bad) > 5 else ""))
    t.check_health(h)
    return f"gain {r['gain_1k'][0]:.2f}/{r['gain_1k'][1]:.2f} dB at {vol} dB"


# ---------------------------------------------------------------- playback scenarios

@rockbox_scenario("codecs", area="playback", weight=12)
def codecs(t: RockboxTorture) -> str | None:
    """A /codectest file, mostly on Now Playing (the worst case): it plays on"""
    if not (f := t.pick_codec_file()):
        return None
    t.ready_to_play()
    h = t.health()
    t.sh(f"play {CODECTEST}/{f}")
    if t.rng.random() < 0.7:
        t.sh("wps")
    time.sleep(t.wait_within(t.rng.uniform(8, 18)))
    t.check_health(h)
    t.expect_playing(f"{CODECTEST}/{f}", f"play {CODECTEST}/{f}")
    return f


@rockbox_scenario("decode", area="playback", weight=10)
def decode(t: RockboxTorture) -> str | None:
    """A /codectest file from its start while the UI, the SD card or nothing
    else works; after_step compares its decode hash with earlier plays"""
    if not (f := t.pick_codec_file()):
        return None
    t.ready_to_play()
    t.sh("stop")
    h = t.health()
    t.sh(f"play {CODECTEST}/{f}")
    hz = t.playing().hz or 44100
    load = t.rng.choice(["keys", "wps", "sd", "none"])
    if load == "keys":                  # browse and scroll, never open a file
        t.keys(" ".join(t.rng.choices(["U", "D", "L", "U+", "D+", "200"], k=20)))
    elif load == "wps":
        t.sh("wps")
    elif load == "sd":
        t.sh(f"sdtest {t.rng.choice([64, 128, 256])} 16 odd", timeout=600)
    # the hash comes after DECODE_FRAMES or at the end; the codec runs at most
    # a few seconds ahead of the output
    time.sleep(t.wait_within(DECODE_FRAMES / max(hz, 8000) + 2))
    t.check_health(h)
    return f"{f} ({load})"


@dataclass(frozen=True)
class CodecPlay:
    """One /codectest file played by codectest: its `decode` message's hash
    and frames (None: none came), the health counters that rose, its
    messages, the log's codec errors and where playback stood before the stop"""

    name: str
    decode: tuple[str, int] | None
    rises: dict[str, int]
    msgs: list[tuple[str, str]]
    codec_errors: list[str]
    status: Status

    @property
    def plays(self) -> bool:
        """As every file must: DECODE_FRAMES frames hashed, no counter risen"""
        return self.decode is not None and self.decode[1] >= DECODE_FRAMES and not self.rises

    def line(self, known_limit: bool) -> str:
        """Its line in the step's output: the verdict, the hash and frames
        or the silence, the counters (underruns always), what the player said"""
        if self.decode:
            h, frames = self.decode
            what = f"decode {h} {frames} frames"
            if frames < DECODE_FRAMES:
                what += f" (not {DECODE_FRAMES})"
        else:
            s = self.status
            what = (f"no decode, {'playing' if s.audio == AUDIO_PLAYING else 'silent'} "
                    f"(audio {s.audio} at {s.elapsed} ms)")
        counters = [f"underruns +{self.rises.get('underruns', 0)}",
                    *(f"{k} +{n}" for k, n in self.rises.items() if k != "underruns")]
        said = [*message_problems(self.msgs),
                *(f"log: {ln.strip()[:100]}" for ln in self.codec_errors[:2])]
        verdict = ("known limit, now plays" if self.plays else "known limit") if known_limit \
            else "ok" if self.plays else "FAIL"
        return "; ".join([f"{self.name}: {verdict}: {what}, {', '.join(counters)}", *said])


def codectest_play(t: RockboxTorture, name: str) -> CodecPlay:
    """NAME played from its start for CODECTEST_PLAY_S (no shell traffic
    meanwhile), then stopped"""
    path = f"{CODECTEST}/{name}"
    mark = len(t.msgs())
    h = t.health()
    t.sh(f"play {path}")
    time.sleep(CODECTEST_PLAY_S)
    after = t.health()
    status = t.playing()
    t.sh("stop")
    time.sleep(CODECTEST_STOP_S)
    msgs = t.msgs()[mark:]
    decodes = [(h8, frames) for kind, text in msgs if kind == "decode"
               for h8, frames, p in [parse_decode(text)] if path.endswith(p)]
    return CodecPlay(name, decodes[-1] if decodes else None,
                     {k: n for k in t.counters if (n := after.num(k) - h.num(k)) > 0},
                     msgs, t.codec_errors(f"play {path}"), status)


@rockbox_scenario("codectest", area="playback", weight=0)
def codectest(t: RockboxTorture) -> str | None:
    """Every /codectest file once, from its start, for CODECTEST_PLAY_S (off
    by default: --only codectest), a line each at the end of the step's
    output. A file must hash its first DECODE_FRAMES frames (its `decode`
    message) with no health counter rising, unless the player lists it as a
    known limit (slow_codecs): then its line says what it did ("known
    limit, now plays" when it played as the others must) and what it put on
    the screen is no failure."""
    files = sorted(t.codec_files(limits=True))
    if not files:
        t.fail(f"no test files in {CODECTEST}")
        return None
    t.ready_to_play()
    t.sh("stop")
    lines: list[str] = []
    now_play: list[str] = []
    limits = failed = 0
    try:
        for name in files:
            p = codectest_play(t, name)
            limit = t.known_limit(name)
            lines.append(p.line(limit))
            if limit:
                limits += 1
                now_play += [name] if p.plays else []
                t.step_expected += [re.compile(f"^{re.escape(text)}$")
                                    for kind, text in p.msgs if kind != "decode"]
            elif not p.plays:
                failed += 1
                t.fail(lines[-1])
    finally:
        t.transcript += ["", "codectest, a line per file:", *lines]
    return (f"{len(files)} files, {failed} failed, {limits} known limits"
            + (f" (now play: {', '.join(now_play)})" if now_play else ""))


@rockbox_scenario("heapfloor", area="playback", weight=2)
def heapfloor(t: RockboxTorture) -> str | None:
    """Free memory while a /codectest file plays (Now Playing up half the
    time) against the workspace's `heap_floor` (bytes): a low-RAM port whose
    theme, Bluetooth or codec leaves less fails here before the user meets
    "Not enough memory". Only for a port that caps its playback buffer: one
    whose buffer takes all free memory reads near 0 while playing by design,
    so without the key the step skips. The note keeps free memory at rest
    (after a stop) and while playing, the buffer's size and the output
    sink, for the port's memory ledger."""
    if not (floor := t.target.conf.integer("heap_floor", 0)):
        return t.skip("no heap_floor in the workspace config")
    if not (f := t.pick_codec_file()):
        return None
    t.ready_to_play()
    t.sh("stop")
    rest = t.health()
    t.sh(f"play {CODECTEST}/{f}")
    wps = t.rng.random() < 0.5
    if wps:
        t.sh("wps")
    time.sleep(t.wait_within(t.rng.uniform(6, 12)))
    playing = t.check_health(rest)
    t.expect_playing(f"{CODECTEST}/{f}", f"play {CODECTEST}/{f}")
    free = playing.num("free")
    if free < floor:
        t.fail(f"{free} B free while playing {f}, under the floor {floor}")
    bt = parse_bt_status(t.sh("bt stack status")) if t.pc else None
    sink = "" if bt is None else f", sink {bt.sink}{' to ' + bt.addr if bt.addr else ''}"
    return (f"{f}{' (wps)' if wps else ''}: free {rest.num('free')} at rest, {free} playing "
            f"(abuf {playing.num('abuf')}){sink}; floor {floor}")


@rockbox_scenario("linein", area="audio", weight=4)
def linein_tone(t: RockboxTorture) -> str | None:
    """The wired output on this PC's Line In (`arb linein serve`): the tone
    file's two tones whole, at a steady level, that of earlier steps, and
    no sample slips (clicks) in its loud part (a capture that slipped is
    kept as NNN-linein-tone.wav)"""
    if not linein.running(linein.directory(t.target.ws)):
        return t.skip("no Line In capture running (arb linein serve)")
    with t.wired():
        h = t.health()
        tp = t.play_tone(t.volume_db)
    if tp is None:
        return None
    bad = tp.problems()
    note = tp.check.note
    if tp.level is not None:
        note += f" at {tp.level:.1f} dBFS"
        if t.linein_db:
            ref = sorted(t.linein_db)[len(t.linein_db) // 2]
            if abs(tp.level - ref) > LINEIN_DB:
                bad.append(f"level {tp.level:.1f} dBFS, earlier steps {ref:.1f}")
        t.linein_db.append(tp.level)
    slipped = tone_slips(tp.check.tone[1:9], t.step_file("tone", ".wav"))
    bad += slipped
    t.transcript += ["", "Line In:", tp.check.report(), *slipped]
    if bad:
        t.fail(f"{tp.advance}; " + "; ".join(bad[:4]))
    t.check_health(h)
    return note


@rockbox_scenario("linein-hour", area="audio", weight=0)
def linein_hour(t: RockboxTorture) -> str | None:
    """An hour of the tone file on repeat on the wired output (the port
    checklist's "no dropouts in an hour"; run when asked, --only): in each
    HOUR_WINDOW_S of Line In the tone heard and no dropout in its loud
    seconds, playback still on the tone, and no health counter (underruns,
    stalls) risen. Only short shell replies meanwhile (long ones slip DAC
    samples)."""
    directory = linein.directory(t.target.ws)
    if not linein.running(directory):
        return t.skip("no Line In capture running (arb linein serve)")
    bad: list[str] = []
    tone_s = windows = 0
    with t.wired():
        t.sh(f"vol {t.volume_db}")
        t.sh(f"repeat {REPEAT_ONE}")
        try:
            h = t.health()
            since = datetime.now(UTC)
            t.sh(f"play {t.tone}")
            end = time.monotonic() + HOUR_S
            while not bad and not t.problems and (left := end - time.monotonic()) > 0:
                time.sleep(min(HOUR_WINDOW_S, left))
                until = datetime.now(UTC)
                s = t.playing()
                h = t.check_health(h)
                time.sleep(linein.LAG_S + 1.5)  # the capture publishes each second after it
                tc = linein.tone_check(directory, since, until, need=HOUR_WINDOW_S // 4)
                since, windows, tone_s = until, windows + 1, tone_s + len(tc.tone)
                t.transcript += ["", f"Line In window {windows}:", tc.report()]
                if s.audio != AUDIO_PLAYING or s.path != t.tone:
                    bad.append(f"stopped in window {windows} (audio {s.audio}, playing {s.path})")
                bad += [f"window {windows}: {p}" for p in tc.problems]
        finally:
            t.sh("repeat 0")
    note = f"{windows} windows of {HOUR_WINDOW_S} s, {tone_s} tone s"
    if bad:
        t.fail(f"{note}; " + "; ".join(bad[:4]))
    return note


@rockbox_scenario("fm-hour", area="fm", weight=0, needs={FM_MONITOR})
def fm_hour(t: RockboxTorture) -> str | None:
    """An hour of the FM monitor on the workspace's reference station ([fm]
    station, else one of FM_KHZ) on the wired output at 0 dB (fm-radio.md's
    "an hour of the FM monitor with no capture overruns"; run when asked,
    --only): in each HOUR_WINDOW_S the capture running, no overrun, no
    health counter risen, and on Line In, when it runs, the radio heard for
    half the window or more. Dry spells (the monitor playing silence while
    its ring refills) go in the note."""
    khz = t.target.ws.section("fm").integer("station", 0) or t.rng.choice(FM_KHZ)
    directory = linein.directory(t.target.ws)
    heard = linein.running(directory)
    bad: list[str] = []
    windows = dry = 0
    heard_s = 0.0
    with t.wired():
        t.sh("vol 0")
        h = t.health()
        if FM_TUNE in t.features:
            t.fm_tune(khz)
        else:
            t.sh(f"radio {khz}")
        try:
            time.sleep(3)               # the screen up, the capture started
            p = fm_periods(" ".join(t.sh("fmmon")))
            since = datetime.now(UTC)
            end = time.monotonic() + HOUR_S
            while not bad and not t.problems and (left := end - time.monotonic()) > 0:
                time.sleep(min(HOUR_WINDOW_S, left))
                until = datetime.now(UTC)
                reply = " ".join(t.sh("fmmon"))
                q = fm_periods(reply)
                h = t.check_health(h)
                windows += 1
                if not p or not q or q[0] <= p[0]:
                    bad.append(f"window {windows}: the capture not running: {reply[:100]}")
                elif q[1] > p[1]:
                    bad.append(f"window {windows}: capture overruns +{q[1] - p[1]}")
                elif q[2] > p[2]:
                    dry += q[2] - p[2]
                if heard:
                    time.sleep(linein.LAG_S + 1.5)  # the capture publishes each second after it
                    x, rate = linein.recording(directory, since, until,
                                               floor_dbfs=fmcheck.FM_FLOOR_DBFS)
                    secs = len(x) / rate if rate else 0.0
                    heard_s += secs
                    if secs < HOUR_WINDOW_S / 2:
                        bad.append(f"window {windows}: the radio on Line In {secs:.0f} s")
                p, since = q, until
        finally:
            if FM_TUNE in t.features:
                t.fm_tune(None)
            else:
                t.home()
            t.sh(f"vol {t.volume_db}")
    note = f"{khz} kHz, {windows} windows of {HOUR_WINDOW_S} s, ran dry {dry} times"
    if heard:
        note += f", the radio {heard_s:.0f} s on Line In"
    if bad:
        t.fail(f"{note}; " + "; ".join(bad[:4]))
    return note


@rockbox_scenario("volume", area="audio", weight=2)
def volume(t: RockboxTorture) -> str | None:
    """The tone's loud part on Line In at volume_db and a random step below:
    the level moves by the step (the port's volume table, as heard)"""
    if not linein.running(linein.directory(t.target.ws)):
        return t.skip("no Line In capture running (arb linein serve)")
    down = t.rng.choice(VOLUME_STEPS)
    with t.wired():
        h = t.health()
        plays = [t.play_tone(t.volume_db), t.play_tone(t.volume_db - down)]
    what = f"{t.volume_db} and {t.volume_db - down} dB"
    if not all(plays):
        return what
    a, b = (tp for tp in plays if tp)
    t.transcript += ["", "Line In:", a.check.report(), b.check.report()]
    if bad := a.problems() + b.problems():
        t.fail("; ".join(bad[:4]))
    elif a.level is None or b.level is None:
        t.fail("no level read")
    elif abs(a.level - b.level - down) > VOLUME_TOL_DB:
        t.fail(f"{down} dB down moved the level {a.level - b.level:.1f} dB "
               f"({a.level:.1f} -> {b.level:.1f} dBFS)")
    t.check_health(h)
    if a.level is None or b.level is None:
        return what
    return f"{what}: {a.level:.1f} -> {b.level:.1f} dBFS"


@rockbox_scenario("video", area="playback", weight=4)
def video(t: RockboxTorture) -> str | None:
    """Video Player on a random /video file, opened as a user does (the
    browser on it, Select: viewers.config must give its type to the Video
    Player, or the browser hides it), random keys, then out (its stats are
    judged with the messages); none where the build has no Video Player"""
    opened = open_video(t)
    if not isinstance(opened, tuple):
        return opened
    v, h = opened
    time.sleep(t.rng.uniform(4, 20))
    # now and then Select held: its menu, which the keys after it may leave
    # open on any item, for the exit to find its way out of
    t.plugin_keys(t.rng.choices(["U", "D", "L", "R", "S", "S+", "200", "1000"],
                                weights=[3, 3, 3, 3, 3, 1, 3, 3], k=10))
    time.sleep(2)
    if TOUCH_GESTURES in t.features and t.rng.random() < VIDEO_STROKE_P and \
            t.in_plugin() and image_has(t.image, PLUGIN_EDGES_SYMBOL):
        return v + stroke_out(t, h, "video", card=True)
    return close_video(t, v, h)


@rockbox_scenario("videostroke", area="playback", weight=0, needs={TOUCH_GESTURES})
def videostroke(t: RockboxTorture) -> str | None:
    """video's step always left by an edge's stroke (stroke_out), as
    mpegstroke's for the MPEG player: the TS28's ts28-next18 left it by the
    Back stroke 0 of 2 times where earlier builds did 9 of 9. Off by
    default (name it with --only)"""
    opened = open_video(t)
    if not isinstance(opened, tuple):
        return opened
    v, h = opened
    time.sleep(t.rng.uniform(4, 12))
    return v + stroke_out(t, h, "video")


@rockbox_scenario("videohold", area="playback", weight=1, needs={TOUCH_GESTURES})
def videohold(t: RockboxTorture) -> str | None:
    """A finger held still on the Video Player's menu card for VIDEO_HOLD_S,
    past the recovery watchdog's 20 s heartbeat (the TS28's feel session,
    12/16: the card drawn again for every repeat of a held touch, and the
    panel's buffered send never waited, so no other thread ran, the touch
    thread that would see the lift included: the watchdog's reset). The
    player must still answer, then the exit as video's"""
    opened = open_video(t)
    if not isinstance(opened, tuple):
        return opened
    v, h = opened
    time.sleep(3)
    t.plugin_keys(["S+"])               # its menu card: Select held
    w, ht = t.target.lcd.width, t.target.lcd.height
    # where the feel session's finger was (46,214 of 240x320)
    t.keys(f"@{w // 5}:{ht * 2 // 3}{'+' * VIDEO_HOLD_S} 1000")
    what = f"{v}, a finger held {VIDEO_HOLD_S} s on its menu card"
    if not t.in_plugin():
        t.fail(f"{what}: the plugin closed ({t.screen('videohold')})")
        return what
    return what + close_video(t, "", h)


def open_video(t: RockboxTorture) -> tuple[str, Health] | str | None:
    """video's start: a random /video file opened in the Video Player as a
    user does. Its file and the health before it; or the step's result when
    the step ends here (skipped, or failed)"""
    vids = [v for v in ls_entries(t.sh(f"ls {VIDEO_DIR}")) if v.lower().endswith(VIDEO_EXT)]
    if not vids:
        return t.skip(f"no videos in {VIDEO_DIR}")
    viewers = PurePosixPath(VIDEO_PLAYER).parent
    if PurePosixPath(VIDEO_PLAYER).name not in ls_entries(t.sh(f"ls {viewers}")):
        return t.skip(f"no {VIDEO_PLAYER}: not built for this player")
    v = t.rng.choice(vids)
    t.ready_to_play()
    # Its settings at their defaults, so its stats compare across steps (the
    # keys below can change them in its menu)
    t.sh(f"rm {VIDEO_CFG}")
    h = t.health()
    # Home first: leaving a browser (the last video's) saves its file over
    # where Files opens (TS17 ac video steps 2-18 opened on the last clip)
    t.home()
    t.sh(f"browse {VIDEO_DIR}/{v}")     # where Files opens next, as Show in Files
    if t.menu("files") != ACT_FILEBROWSER:
        t.menu_fail(f"Files did not open for {v}")
        return v
    sel = t.selection()
    if sel is not None and not (sel.item and v.startswith(sel.item)):
        # the TS28's browser hid every video: the type was the YP3's and
        # TS17's only (rockbox 3a9c91b0)
        t.fail(f"the browser doesn't list {v} (on {sel.item!r}): its type isn't "
               "the Video Player's in viewers.config")
        return v
    t.keys("S")
    if not t.wait_in_plugin():
        t.fail(f"Select on {v} in the browser opened no plugin")
        return v
    return v, h


def close_video(t: RockboxTorture, v: str, h: Health) -> str:
    """video's end: out by its menu's Quit (VIDEO_EXIT), the health as
    before it (H). V: the step's result"""
    t.plugin_keys(VIDEO_EXIT.split())
    # the screen those left, before the other exits' keys change it
    # (torture 18 step 39: was the menu open?)
    shot = t.screen("video") if t.in_plugin() else ""
    if not t.close_plugin():
        t.fail(f"did not exit ({shot})")
        t.boot()
        return v
    t.check_health(h)
    return v


def stroke_out(t: RockboxTorture, h: Health, label: str,
               ignore: tuple[str, ...] = (), card: bool = False) -> str:
    """Out of a video plugin by an edge's stroke, as the core takes them
    (the TS28's hands: five strokes up were seeks, two in from the left did
    nothing; the MPEG player had no way out by touch): Home must give the
    main menu, Back the browser it was opened from. CARD: random keys may
    have left its menu card open, where Back closes the card as a menu's
    Back does (the Video Player's; TS28 hold1216 steps 1 and 4), and a
    second Back stroke leaves. LABEL names the shots; IGNORE as
    check_health's"""
    home = t.rng.random() < 0.5
    t.keys(f"{t.home_swipe if home else t.back_swipe} {SWIPE_WAIT_MS}")
    what = f", left by the {'Home' if home else 'Back'} stroke"
    if card and not home and t.in_plugin():
        t.keys(f"{t.back_swipe} {SWIPE_WAIT_MS}")
        what += " twice (its card open?)"
    want = ACT_MAINMENU if home else ACT_FILEBROWSER
    if t.in_plugin():
        t.fail(f"{what[2:]}: still in the plugin ({t.screen(label)})")
        if not t.close_plugin():
            t.boot()
            return what
    elif (act := t.health().num("act")) != want:
        t.fail(f"{what[2:]}: act {act} ({ACT_NAMES[act]}), not {ACT_NAMES[want]} "
               f"({t.screen(label)})")
    t.check_health(h, ignore=ignore)
    return what


@rockbox_scenario("mpegstroke", area="playback", weight=0, needs={TOUCH_GESTURES})
def mpegstroke(t: RockboxTorture) -> str | None:
    """mpeg's step left by an edge's stroke (stroke_out) instead of its menu's
    Quit. Off by default (name it with --only) until every build in use has
    the MPEG player's touch exits (ts28-next 11110671)"""
    return mpeg_step(t, stroke=True)


@rockbox_scenario("mpeg", area="playback", weight=2)
def mpeg(t: RockboxTorture) -> str | None:
    """The MPEG player on a random /video MPEG file, opened from the browser
    as video's are, with music playing first in half the steps (the TS28's
    hands session: "Out of memory in stream_init" from Files after music,
    the radio and the Video Player: it takes the largest free block, and
    the step's messages judge that splash), random keys, then out (video's
    VIDEO_EXIT: its menu ends in Quit too); none where the build has no
    MPEG player"""
    return mpeg_step(t, stroke=False)


def mpeg_step(t: RockboxTorture, stroke: bool) -> str | None:
    """mpeg's step, left by an edge's stroke with STROKE (mpegstroke)"""
    mpgs = [v for v in ls_entries(t.sh(f"ls {VIDEO_DIR}")) if v.lower().endswith(MPEG_EXT)]
    if not mpgs:
        return t.skip(f"no MPEG files in {VIDEO_DIR}")
    viewers = PurePosixPath(MPEG_PLAYER).parent
    if PurePosixPath(MPEG_PLAYER).name not in ls_entries(t.sh(f"ls {viewers}")):
        return t.skip(f"no {MPEG_PLAYER}: not built for this player")
    v = t.rng.choice(mpgs)
    t.ready_to_play()
    what = v
    if t.rng.random() < 0.5 and (f := t.pick_codec_file()):
        t.sh(f"play {CODECTEST}/{f}")
        time.sleep(2)
        what += f", after {f} playing"
    h = t.health()
    t.home()
    t.sh(f"browse {VIDEO_DIR}/{v}")
    if t.menu("files") != ACT_FILEBROWSER:
        t.menu_fail(f"Files did not open for {v}")
        return what
    t.keys("S")
    if not t.wait_in_plugin():
        t.fail(f"Select on {v} in the browser opened no plugin")
        return what
    time.sleep(t.rng.uniform(4, 12))
    t.plugin_keys(t.rng.choices(["U", "D", "L", "R", "S", "200", "1000"],
                                weights=[2, 2, 2, 2, 2, 3, 3], k=8))
    time.sleep(2)
    # the music the player stopped for its buffer is not a fault
    if stroke and t.in_plugin():
        return what + stroke_out(t, h, "mpeg", ignore=("underruns",))
    t.plugin_keys(VIDEO_EXIT.split())
    shot = t.screen("mpeg") if t.in_plugin() else ""
    if not t.close_plugin():
        t.fail(f"did not exit ({shot})")
        t.boot()
        return what
    # the music the player stopped for its buffer is not a fault
    t.check_health(h, ignore=("underruns",))
    return what


@rockbox_scenario("codecmix", area="playback", weight=8)
def codecmix(t: RockboxTorture) -> str | None:
    """New playlists started back to back across codec families (each start
    may move the PCM ring or the codec's block), sometimes with an
    unsupported WMA among them: the last one must play. A player whose heap
    refuses WMA (slow_codecs) splashes that refusal: the step may show it
    (the T28M's: a refused start then a start that plays)"""
    pool = t.stress_files() + [f"{CODECTEST}/{f}" for f in t.codec_files()]
    if len(pool) < 3:
        t.fail(f"too few files in {STRESS} and {CODECTEST}")
        return None
    seq = t.rng.sample(pool, t.rng.randint(3, 5))
    if t.rng.random() < 0.3:            # never last: the last one must play
        seq.insert(t.rng.randrange(len(seq) - 1), UNSUPPORTED)
    t.ready_to_play()
    h = t.health()
    if UNSUPPORTED in seq and t.known_limit(PurePosixPath(UNSUPPORTED).name):
        t.step_expected.append(HEAP_REFUSED)
    for f in seq[:-1]:
        t.sh(f"play {f}")
        time.sleep(t.rng.uniform(1, 5))
    t.sh(f"play {seq[-1]}")
    time.sleep(t.wait_within(t.rng.uniform(11, 15)))
    # each start underruns (codecs and longplay count those): this case is
    # about the last track playing at all
    t.check_health(h, ignore=("underruns",))
    t.expect_playing(seq[-1], f"play {seq[-1]}")
    return " ".join(PurePosixPath(f).name for f in seq)


@rockbox_scenario("shuffle", area="playback", weight=8)
def shuffle(t: RockboxTorture) -> str:
    """The codec stress playlist shuffled, with skips and seeks across
    codecs: the last track must play"""
    t.ready_to_play()
    h = t.health()
    t.sh(f"playlist {t.stress_playlist} shuffle")
    t.sh("wps")
    moves = ["R", "R", "R", "L", "R+", "L+", "300", "1500", "4000"]
    script = " ".join(no_folder_skip(t.rng.choice(moves) for _ in range(t.rng.randint(6, 16))))
    t.keys(script, playing=True)
    time.sleep(10)
    t.check_health(h, ignore=("underruns",))    # each skip starts a track
    t.expect_playing(None, f"playlist {t.stress_playlist}")
    return script


ENDSEEK_NEXT_S = 12     # from the seek to the end until the next track plays


@rockbox_scenario("endseek", area="playback", weight=4)
def endseek(t: RockboxTorture) -> str | None:
    """The codec stress playlist shuffled, a track seeked to its last
    seconds: the next track (often another codec, maybe another buffer
    layout) starts within ENDSEEK_NEXT_S (YP3 check run fix5 step 55: an
    underrun in the last chunk left Opus at its end for good)"""
    t.ready_to_play()
    h = t.health()
    t.sh(f"playlist {t.stress_playlist} shuffle")
    t.sh("wps")
    time.sleep(2)
    s0 = t.playing()
    if s0.audio != AUDIO_PLAYING or not s0.length:
        t.fail(f"the playlist did not start (audio {s0.audio}, {s0.path})")
        return None
    holds = 0
    s = s0
    while s.path == s0.path and s.length - s.elapsed > 3000 and holds < 8:
        t.keys("R+", playing=True)
        holds += 1
        time.sleep(1)
        s = t.playing()
    at = f"at {s.elapsed}/{s.length}" if s.path == s0.path else "ended"
    what = f"{s0.path} {at} after {holds} holds"
    end = time.monotonic() + ENDSEEK_NEXT_S
    while s.path == s0.path and s.audio == AUDIO_PLAYING and time.monotonic() < end:
        time.sleep(1)
        s = t.playing()
    if s.path == s0.path and s.audio == AUDIO_PLAYING:
        t.fail(f"next track not started in {ENDSEEK_NEXT_S} s: {s0.path} sits at "
               f"{s.elapsed}/{s.length}")
        return what
    t.check_health(h, ignore=("underruns", "stalls"))   # seeks refill the buffer
    if s.audio == AUDIO_PLAYING:
        t.expect_playing(None, f"playlist {t.stress_playlist}")
    return f"{what} -> {s.path}"


@rockbox_scenario("skips", area="playback", weight=6)
def skips(t: RockboxTorture) -> str | None:
    """Random next, previous, seeks, volume and pause on Now Playing"""
    if not (track := t.library_track()):
        return t.skip("no music library")
    h = t.health()
    t.sh(f"play {track}")
    t.sh("wps")
    moves = ["R", "L", "R+", "L+", "U", "D", "S", "S", "500", "1500"]
    script = " ".join(no_folder_skip(t.rng.choice(moves) for _ in range(25)))
    t.keys(script, playing=True)
    time.sleep(3)
    t.check_health(h)
    return script


@rockbox_scenario("folders", area="playback", weight=4)
def folders(t: RockboxTorture) -> str | None:
    """Next/previous folder on Now Playing (a skip tap, then a seek hold):
    another folder's track plays within FOLDER_BUDGET_S of the hold's release.
    Playback stands still meanwhile: stalls are expected. None where Now
    Playing has no seek hold apart from the skip tap (the player's keys)."""
    if t.player_keys("R+", playing=True) == t.player_keys("R", playing=True):
        return t.skip("Now Playing has no seek hold: no folder skip by keys")
    track = next(filter(None, (t.library_track(album=True) for _ in range(6))), None)
    if not track:
        return t.skip("no album track found")
    t.sh(f"play {track}")
    t.sh("wps")
    time.sleep(3)
    if t.playing().audio != AUDIO_PLAYING:
        return t.skip(f"{track} did not start")
    h = t.health()
    done: list[str] = []
    what = ""
    for _ in range(t.rng.randint(1, 4)):
        key = t.rng.choice(["R", "L"])
        s0 = t.playing()
        folder = PurePosixPath(s0.path).parent
        # the hold's first repeat must come within 1 s of the tap (wps.c):
        # `keys` waits 200 ms after each token, so no pause between
        t.keys(f"{key} {key}+", playing=True)
        t0 = time.monotonic()
        while True:
            s = t.playing()
            secs = time.monotonic() - t0
            moved = PurePosixPath(s.path).parent != folder
            if (s.audio == AUDIO_PLAYING and moved) or secs > FOLDER_WAIT_S:
                break
            time.sleep(0.2)
        done.append(f"{key} {secs:.1f} s")
        what = f"{' '.join(done)} from {folder}"
        if not moved:
            t.fail(f"{what}: still in the folder after {secs:.0f} s (audio {s.audio}, elapsed "
                   f"{s0.elapsed / 1000:.1f} -> {s.elapsed / 1000:.1f} s, {s.path})")
            return what
        if secs > FOLDER_BUDGET_S:
            t.fail(f"{what}: {secs:.1f} s to the next folder (budget {FOLDER_BUDGET_S} s)")
            return what
        time.sleep(t.rng.choice([0.5, 2, 5]))
    t.expect_playing()
    # each folder skip runs the PCM dry while the next folder's playlist is built
    t.check_health(h, ignore=("stalls", "underruns"))
    return what


@rockbox_scenario("longplay", area="playback", weight=4)
def longplay(t: RockboxTorture) -> str | None:
    """A library track on Now Playing for 1-5 min, health every 30 s"""
    if not (track := t.library_track()):
        return t.skip("no music library")
    h = t.health()
    t.sh(f"play {track}")
    t.sh("wps")
    end = time.monotonic() + t.rng.uniform(60, 300)
    while time.monotonic() < end:
        time.sleep(30)
        h = t.check_health(h)
    return track


@rockbox_scenario("theme", area="ui", weight=4)
def theme(t: RockboxTorture) -> str:
    """A theme switch (stops playback, as upstream), then play on Now Playing"""
    cfg = t.rng.choice(t.theme_cfgs)
    t.sh(f"cfg {cfg}")
    time.sleep(4)
    if track := t.library_track():
        h = t.health()
        t.sh(f"play {track}")
        t.sh("wps")
        time.sleep(t.rng.uniform(8, 15))
        t.keys("UL 500")
        t.check_health(h)
    t.sh(f"cfg {t.card_path('t_default.cfg')}")    # left on, cabbiev2 refuses Vorbis and Opus later
    return cfg


@rockbox_scenario("themesweep", area="ui", weight=0)
def themesweep(t: RockboxTorture) -> str | None:
    """Every theme on the card once, in order, one a step, then random ones
    as in `theme` (off by default: --only themesweep): loaded over the main
    menu, then the radio screen and the heaviest codecs where the player has
    a radio (theme_radio_then_codecs), then Now Playing with a track. A skin
    that fails to load is a log failure (skin_engine.c's "(failed)"); the
    free heap, and the playback
    buffer the theme leaves (where playback keeps its buffer after a stop,
    free alone reads 0), are the note's, and both screens are kept beside
    the step to be looked at, with a webcam photo of Now Playing: a slow
    screenshot (16 s on the TS17) tears where a line scrolls, and the
    music outlasts it (`music`; ts17-themesweep 2: a 10 s stress track
    ended mid-shot, the menu's rows under Now Playing's)."""
    if t.theme_sweep is None:
        t.theme_sweep = sorted(f"{THEME_DIR}/{e}" for e in ls_entries(t.sh(f"ls {THEME_DIR}"))
                               if e.endswith(".cfg"))
        t.note(f"{len(t.theme_sweep)} themes to sweep")
    if not t.theme_sweep:
        return theme(t)
    cfg = t.theme_sweep.pop(0)
    name = PurePosixPath(cfg).stem
    t.sh(f"cfg {cfg}")
    time.sleep(4)
    h = t.health()
    shots = [t.screen(f"{name}-menu")]
    heap = f"free {h.num('free')}"
    if "fm" in t.main_menu:
        theme_radio_then_codecs(t)
    t.music()
    t.sh("wps")
    time.sleep(THEME_PLAY_S)
    shots += [t.panel(f"{name}-panel"), t.screen(f"{name}-wps")]
    heap += f", playback buffer {t.health().num('abuf')}"
    t.keys("UL 500")
    t.check_health(h)
    t.sh(f"cfg {t.card_path('t_default.cfg')}")
    return f"{name}: {heap}; {', '.join(shots)}"


def theme_radio_then_codecs(t: RockboxTorture) -> None:
    """themesweep's radio check: the radio screen with the theme's radio
    skin, left by Home, then each of HEAVY_CODECS on the card must play: a
    "not enough memory" refusal, or no playback, is the step's failure with
    the heap it had"""
    if t.menu("fm") != ACT_FM:
        t.menu_fail("main menu -> FM Radio did not open the radio screen")
        t.home()
        return
    t.keys("L 800")                     # a first-run autoscan's question: no
    if not t.home():
        t.fail("Home did not leave the radio screen")
        return
    for f in (f for f in t.codec_files() if f in HEAVY_CODECS):
        t.sh(f"play {CODECTEST}/{f}")
        time.sleep(HEAVY_PLAY_S)
        h = t.health()
        refused = any(HEAP_REFUSED.search(text) for _, text in t.msgs())
        if refused or h.num("audio") != AUDIO_PLAYING:
            t.fail(f"{f} after the radio screen: {'refused' if refused else 'not playing'} "
                   f"(free {h.num('free')}, playback buffer {h.num('abuf')})")
            return


@rockbox_scenario("backdrop", area="ui", weight=2)
def backdrop(t: RockboxTorture) -> str:
    """An image backdrop (BDROP_CFG) over codecs that borrow a block of the
    playback block and ones that do not (BDROP_CODECS), on a build whose
    backdrops give their memory back to such a block (backdrop_yield): each
    must play (no "not enough memory"), the backdrop gone beside a lender
    (none of its pixels left, over the menu and over Now Playing), back
    beside the others after one and after the stop, as the framebuffer
    shows it (backdrop_share). Each track repeats: a shot of the YP4's
    screen takes longer than a clip, whose end would leave Now Playing."""
    if not t.backdrop_yield:
        return t.skip(f"the build's backdrops do not give way (no {BACKDROP_YIELD_SYMBOL})")
    if missing := sorted(set(BDROP_CODECS) - set(ls_entries(t.sh(f"ls {CODECTEST}")))):
        return t.skip(f"not in {CODECTEST}: {', '.join(missing)}")
    t.sh(f"cfg {t.card_path(BDROP_CFG)}")
    time.sleep(4)
    h = t.health()
    ok, share = backdrop_check(t, "menu", True)
    notes = [f"menu {share}"]
    if not ok:
        t.fail(f"the backdrop did not show over the menu: {share}")
    else:
        t.sh(f"repeat {REPEAT_ONE}")
        try:
            for i, f in enumerate(BDROP_CODECS):
                t.sh(f"play {CODECTEST}/{f}")
                if i >= BDROP_MENU_PLAYS:
                    t.sh("wps")
                time.sleep(HEAVY_PLAY_S)
                s = t.health()
                heap = f"free {s.num('free')}, playback buffer {s.num('abuf')}"
                refused = any(HEAP_REFUSED.search(text) for _, text in t.msgs())
                if refused or s.num("audio") != AUDIO_PLAYING:
                    why = "refused" if refused else "not playing"
                    t.fail(f"{f} beside the backdrop: {why} ({heap})")
                    break
                lender = f.endswith(BDROP_LENDERS)
                where = "menu" if i < BDROP_MENU_PLAYS else "wps"
                ok, share = backdrop_check(t, f"{i}-{PurePosixPath(f).stem}", not lender)
                notes.append(f"{PurePosixPath(f).stem} ({where}) {share}")
                if not ok:
                    t.fail(f"{f} ({where}): the backdrop "
                           f"{'stayed beside it' if lender else 'did not come back'}"
                           f": {share} ({heap})")
                    break
        finally:
            t.sh("repeat 0")
        t.sh("stop")
        time.sleep(2)
        ok, share = backdrop_check(t, "stopped", True)
        notes.append(f"stopped {share}")
        if not ok:
            t.fail(f"the backdrop did not come back after the stop: {share}")
    t.check_health(h)
    t.sh(f"cfg {t.card_path('t_default.cfg')}")
    time.sleep(4)
    t.sh(f"cfg {t.card_path('t_wake.cfg')}")
    return "; ".join(notes)


def backdrop_check(t: RockboxTorture, what: str, shown: bool) -> tuple[bool, str]:
    """Whether the backdrop shows (SHOWN) or not within BDROP_SHOTS
    screenshots, and the share of the screen in its colour; the last shot
    is kept beside the step as WHAT (what a given-back backdrop leaves)"""
    for n in range(BDROP_SHOTS):
        if n:
            time.sleep(1)
        try:
            im, _ = screenshot(lambda line: t.reply(line, 60), t.target.lcd)
        except ArbError as e:
            return False, f"no screenshot: {e}"
        share = backdrop_share(im)
        if ok := share >= BDROP_SHOWN if shown else share <= BDROP_GONE:
            break
    png = t.step_file(what, ".png")
    fb.scaled(im).save(png)
    return ok, f"{share:.0%}" if ok else f"{share:.0%} ({png.name})"


@rockbox_scenario("albumart", area="ui", weight=2)
def albumart(t: RockboxTorture) -> str:
    """Album art over the AA_TRACKS playlist in AA_CFG's skin: each track's
    cover shows in its box (aa_share), embedded, from a large source, from
    the folder, beside a codec that borrows a block; each track plays (no
    "not enough memory"); the heap beside each, for themes' budgets."""
    if not t.albumart:
        return t.skip(f"the build has no album art (no {ALBUMART_SYMBOL})")
    t.sh(f"cfg {t.card_path(AA_CFG)}")
    time.sleep(4)
    h = t.health()
    notes = []
    t.sh(f"playlist {t.card_path(f'{AA_DIR}/{AA_PLAYLIST}')}")
    t.sh("wps")
    try:
        for name, rgb, _ in AA_TRACKS:
            path = t.card_path(f"{AA_DIR}/{name}")
            deadline = time.time() + AA_TRACK_S + 30
            while (s := t.playing()).path != path:
                if time.time() > deadline or s.audio == 0:
                    t.fail(f"{name} never played (playing {s.path})")
                    return "; ".join(notes)
                time.sleep(2)
            time.sleep(3)
            s = t.health()
            heap = f"free {s.num('free')}, playback buffer {s.num('abuf')}"
            if any(HEAP_REFUSED.search(text) for _, text in t.msgs()):
                t.fail(f"{name} beside its cover: refused ({heap})")
                break
            want = rgb or AA_FOLDER_RGB
            try:
                im, _ = screenshot(lambda line: t.reply(line, 60), t.target.lcd)
            except ArbError as e:
                t.fail(f"{name}: no screenshot: {e}")
                break
            share = aa_share(im, t.target.lcd, want)
            png = t.step_file(PurePosixPath(name).stem, ".png")
            fb.scaled(im).save(png)
            notes.append(f"{name} {share:.0%} ({heap})")
            if share < AA_SHOWN:
                t.fail(f"{name}: its cover is not in the box: {share:.0%} ({png.name}; {heap})")
                break
    finally:
        t.sh("stop")
        time.sleep(2)
        t.check_health(h)
        t.sh(f"cfg {t.card_path('t_default.cfg')}")
        time.sleep(4)
        t.sh(f"cfg {t.card_path('t_wake.cfg')}")
    return "; ".join(notes)


@rockbox_scenario("aaheap", area="ui", weight=0)
def aaheap(t: RockboxTorture) -> str | None:
    """Every theme on the card once, in order, one a step (off by default:
    --only aaheap), for themes' heap budgets with album art: each of
    AA_HEAP_TRACKS plays under it with its cover; the note has the free
    heap, the playback buffer and the cover area (aa: 0 when the heap had
    no room beside the rest, or the theme shows no covers) for each, with
    a screenshot to see the cover. A track the heap refuses fails."""
    if not t.albumart:
        return t.skip(f"the build has no album art (no {ALBUMART_SYMBOL})")
    if t.aa_heap_sweep is None:
        t.aa_heap_sweep = sorted(f"{THEME_DIR}/{e}" for e in ls_entries(t.sh(f"ls {THEME_DIR}"))
                                 if e.endswith(".cfg"))
        t.note(f"{len(t.aa_heap_sweep)} themes to measure")
    if not t.aa_heap_sweep:
        return t.skip("every theme measured")
    cfg = t.aa_heap_sweep.pop(0)
    theme_name = PurePosixPath(cfg).stem
    t.sh(f"cfg {cfg}")
    time.sleep(4)
    h = t.health()
    notes = []
    try:
        for name, _, _ in AA_HEAP_TRACKS:
            path = t.card_path(f"{AA_HEAP_DIR}/{name}")
            t.sh(f"play {path}")
            t.sh("wps")
            deadline = time.time() + 30
            while (s := t.playing()).path != path or s.audio == 0:
                if time.time() > deadline:
                    t.fail(f"{theme_name}: {name} never played (playing {s.path})")
                    return "; ".join(notes)
                time.sleep(2)
            time.sleep(5)
            s = t.health()
            heap = f"free {s.num('free')} abuf {s.num('abuf')} aa {s.num('aa')}"
            if any(HEAP_REFUSED.search(text) for _, text in t.msgs()):
                t.fail(f"{theme_name}: {name} refused ({heap})")
                break
            shot = t.screen(f"{theme_name}-{PurePosixPath(name).stem}")
            notes.append(f"{name} {heap} ({shot})")
    finally:
        t.sh("stop")
        time.sleep(2)
        t.check_health(h)
        t.sh(f"cfg {t.card_path('t_default.cfg')}")
        time.sleep(4)
    return f"{theme_name}: {'; '.join(notes)}"


# ---------------------------------------------------------------- UI scenarios

@rockbox_scenario("monkey", area="ui", weight=8)
def monkey(t: RockboxTorture) -> str:
    """60 random keys anywhere over music, then back out (they may reach a
    menu's power-off: `dryoff` makes it an expected return) and Home. Back
    alone may not leave where the keys went (in the keyboard it deletes a
    letter), and the next steps' shell screens (`wps`, `run`) open over
    what is left, where a Home stops at it (TS28 night1215 631: a keyboard
    left open under 4 steps, homedeep 635 failed on it)."""
    t.music()
    h = t.health()
    script = " ".join(no_folder_skip(t.rng.choices(MONKEY_KEYS, MONKEY_WEIGHTS, k=60)))
    t.keys(script)
    t.keys("L L L L L")
    t.check_health(h)
    if not t.home():
        t.fail("no Home after the random keys: booted again")
    t.main_menu_check()
    return script


def plugin_choices(t: RockboxTorture, cat: str) -> list[str]:
    """A plugin folder's .rock files and its subfolders ("NAME/"), less
    PLUGIN_SKIP and hidden folders (games/.picross/: a plugin's data)"""
    return [e for e in ls_entries(t.sh(f"ls {ROCKS}/{cat}"))
            if (e.endswith(".rock") and e not in PLUGIN_SKIP)
            or (e.endswith("/") and not e.startswith("."))]


@rockbox_scenario("plugins", area="plugins", weight=6)
def plugins(t: RockboxTorture) -> str | None:
    """A random plugin over music, keys, then out with the player's keys (no
    health check: plugins take the CPU)"""
    t.music()
    cat = t.rng.choice(PLUGIN_DIRS)
    choices = plugin_choices(t, cat)
    if not choices:
        return t.skip(f"no plugins in {ROCKS}/{cat}")
    pick = t.rng.choice(choices)
    if pick.endswith("/"):
        # a port's collection (games/arduboy/: a .rock per game) is one
        # choice, then one of its games; a folder without any is a plugin's
        # data (games/pokitto_astarok/): one of the folder's own plugins then
        sub = f"{cat}/{pick.rstrip('/')}"
        if rocks := [r for r in plugin_choices(t, sub) if not r.endswith("/")]:
            cat, pick = sub, t.rng.choice(rocks)
        elif own := [r for r in choices if not r.endswith("/")]:
            pick = t.rng.choice(own)
        else:
            return t.skip(f"no plugins in {ROCKS}/{cat}")
    return try_plugin(t, f"{cat}/{pick}")


@rockbox_scenario("pluginsweep", area="plugins", weight=0)
def pluginsweep(t: RockboxTorture) -> str | None:
    """Every plugin once, in order, one a step, then random ones as in
    `plugins` (off by default: --only pluginsweep): a plugin that hangs or
    crashes the player is that step's failure, its `run` in the crash
    file's commands. At the volume floor: the sweep measures no audio, and
    for hours of games that beep a player's jack can reach someone's
    headphones (YP4 sweep 2026-12-17)."""
    if t.sweep is None:
        t.sweep = []
        for cat in PLUGIN_DIRS:
            for e in plugin_choices(t, cat):
                if not e.endswith("/"):
                    t.sweep.append(f"{cat}/{e}")
                    continue
                sub = f"{cat}/{e.rstrip('/')}"
                t.sweep += [f"{sub}/{r}" for r in plugin_choices(t, sub) if not r.endswith("/")]
        t.sweep.sort()
        t.note(f"{len(t.sweep)} plugins to sweep")
    if not t.sweep:
        return plugins(t)
    t.sh(f"vol {VOLUME_FLOOR_DB}")      # a boot sets volume_db
    t.music()
    t.sh(f"vol {VOLUME_FLOOR_DB}")      # music() may boot first
    return try_plugin(t, t.sweep.pop(0))


def try_plugin(t: RockboxTorture, p: str) -> str:
    """P (under ROCKS) run, random keys (Select starts a game from its start
    menu), then out with the player's keys; a known refusal (its splash
    seen) is a note and a reboot"""
    if splash := KNOWN_PLUGIN_SPLASHES.get(p.rsplit("/", 1)[-1]):
        t.step_expected.append(re.compile(splash))
    t.sh(f"run {ROCKS}/{p}")
    time.sleep(3)
    t.plugin_keys(t.rng.choices(["U", "D", "L", "R", "S", "200"], k=20))
    if not t.close_plugin():
        why = KNOWN_EXIT_REFUSALS.get(p.rsplit("/", 1)[-1])
        if why and any(kind == "splash" and re.search(why, text) for kind, text in t.msgs()):
            t.note(f"{p} refused to quit, as upstream does (splash {why}); rebooted")
        else:
            t.fail(f"did not exit (no way out with the player's keys: a keymap bug; "
                   f"{t.screen('plugin')})")
        t.boot()
    else:
        t.main_menu_check()
    return p


# RockGPT (apps/, its model beside it) draws in colours of its own, whatever
# the theme (rockgpt.c): its suggestion chips, the sparkle by each reply
ROCKGPT = f"{ROCKS}/apps/rockgpt.rock"
ROCKGPT_CHIP = (54, 55, 68)
ROCKGPT_SPARK = (170, 110, 255)
ROCKGPT_DIM = (92, 92, 106)     # the bot's thoughts and a reply's action row (C_DIM)
ROCKGPT_INPUT = (46, 46, 56)    # the message box (C_INPUT), below the chat
ROCKGPT_START_S = 10            # the model loads, the greeting toast goes
ROCKGPT_ANSWER_S = 60           # the bot's turn begun (a sparkle)
ROCKGPT_REPLY_S = 20            # its thinking (up to ~10 s), then the reply runs on


def colour_mask(im: Image.Image, rgb: tuple[int, int, int]) -> np.ndarray:
    """Where a framebuffer read (screenshot()) is RGB as LCD_RGBPACK keeps it:
    exact, so neighbouring shades stay apart (RockGPT's keys are two steps
    off its chips)"""
    return np.all(np.asarray(im) == np.array(rgb565(*rgb), dtype=np.uint8), axis=-1)


def rockgpt_chips(im: Image.Image) -> list[int]:
    """The rows of RockGPT's suggestion chips' centres: they are centred, so
    a chip's rows have its colour in the middle columns (between its
    letters)"""
    mid = im.width // 2
    rows = colour_mask(im, ROCKGPT_CHIP)[:, mid - 8:mid + 8].any(axis=1)
    out, start = [], None
    for y, on in enumerate([*rows, False]):
        if on and start is None:
            start = y
        elif not on and start is not None:
            if y - start >= 8:
                out.append((start + y) // 2)
            start = None
    return out


def rockgpt_replied(im: Image.Image) -> bool:
    """Whether the bot's turn began: its sparkle at the left, below the
    header (it shows while it thinks), or dim lines in the bot's column
    above the message box (its thoughts; a finished reply's action row). A
    long reply scrolls the sparkle away before the next shot (TS17 torture
    2026-12-11 step 231: the reply on screen, no sparkle). Before the bot's
    turn nothing dim is drawn there: the empty screen's chips are centred
    and bright, the placeholder is in the message box."""
    top = im.height // 10
    if colour_mask(im, ROCKGPT_SPARK)[top:, :im.width // 12].any():
        return True
    box = np.flatnonzero(colour_mask(im, ROCKGPT_INPUT)[top:].any(axis=1))
    if not box.size:                # not the chat (its loading screen is dim)
        return False
    chat = colour_mask(im, ROCKGPT_DIM)[top:top + int(box[0]), im.width // 12:im.width // 3]
    return bool(chat.any())


@rockbox_scenario("rockgpt", area="plugins", weight=2)
def rockgpt(t: RockboxTorture) -> str | None:
    """RockGPT takes a suggestion and answers, then quits with the player's
    keys. Its chips are found on its screen, whatever the font: the last one
    tapped on a touchscreen, one reached with Up on keys; the bot's sparkle
    shows its turn began, and the step waits through its thinking and the
    reply before the exit (a hang there fails the exit, a crash the step)"""
    if not {"rockgpt.rock", "rockgpt.llm"} <= set(ls_entries(t.sh(f"ls {ROCKS}/apps"))):
        return t.skip("no RockGPT or its model on the card")
    t.sh("stop")                        # it takes the audio buffer
    # It draws nothing while the LCD sleeps, so the shots below would keep
    # the frame from before: lit throughout (TS17 torture ac-t1 step 57
    # slept 6 s after the prompt, with what random keys left; test ts17-ae
    # step 40 20 s after, with t_wake.cfg's, before the reply began)
    t.sh(f"cfg {t.card_path('t_lit.cfg')}")

    def shot() -> Image.Image:
        return screenshot(lambda line: t.reply(line, 60), t.target.lcd)[0]

    t.run_plugin(ROCKGPT)
    if not t.wait_in_plugin():
        t.fail(f"did not start ({t.screen('rockgpt')})")
        t.sh(f"cfg {t.card_path('t_wake.cfg')}")
        return None
    time.sleep(ROCKGPT_START_S)
    answered = False
    if not (chips := rockgpt_chips(shot())) and "touch" not in t.target.capabilities:
        # a keypad build first shows the way out until a key (exit_hint(),
        # plugins/lib/text_screen.c; TS17 laptop 1215 steps 204, 230, 622).
        # Up: on its own screen it only moves the cursor the keys below reset
        t.plugin_keys(["U"])
        time.sleep(ROCKGPT_START_S)
        chips = rockgpt_chips(shot())
    if not chips:
        t.fail(f"no suggestion chips on its screen ({t.screen('rockgpt')})")
    else:
        if "touch" in t.target.capabilities:
            t.plugin_keys([f"@{t.target.lcd.width // 2}:{chips[-1]}"])
        else:
            # from the keyboard, whichever row its cursor is on: Up through
            # the rows to the last chip, then up the chips (the first stays)
            t.plugin_keys(["U"] * 5 + ["S"])
        end = time.monotonic() + ROCKGPT_ANSWER_S
        while not answered and time.monotonic() < end and t.in_plugin():
            time.sleep(5)
            answered = rockgpt_replied(shot())
        if not answered:
            t.fail(f"no reply within {ROCKGPT_ANSWER_S} s ({t.screen('rockgpt')})")
        else:
            time.sleep(ROCKGPT_REPLY_S)
    if not t.close_plugin():
        t.fail(f"did not exit with the player's keys ({t.screen('plugin')})")
        t.boot()
    # once it closed: it drops the shell's UI event, so a cfg sent to it
    # waited for the next shell request, unloaded, and the main menu missed
    # the shell's pings until then (TS28 night1215 552, 633: ~100 s)
    t.sh(f"cfg {t.card_path('t_wake.cfg')}")
    return "asked a suggestion, the bot answered" if answered else None


@rockbox_scenario("menus", area="ui", weight=6)
def menus(t: RockboxTorture) -> str:
    """A random main menu entry by keys over music, a random walk, and Home
    must bring the main menu back (no screen that traps the keys)"""
    t.music()
    # not Plugins: a game started by random keys need not quit on Back
    item = t.rng.choice([i for i in ("files", "database", "settings", "playlists", "system",
                                     "shortcuts") if i in t.main_menu])
    h = t.health()
    act = t.menu(item)
    walk = " ".join(t.rng.choices(["D", "D", "U", "S", "L", "300"], k=12))
    t.keys(walk)
    if act is None or not t.home():
        t.fail(f"Home did not reach the main menu (act {act})")
    t.check_health(h)
    return f"{item}: {walk}"


@rockbox_scenario("dbdeep", area="db", weight=4)
def dbdeep(t: RockboxTorture) -> str | None:
    """Deep into the database, Home, Database again: the next visit must
    start at the root (a stale table once spun the UI until the watchdog)"""
    if "database" not in t.main_menu:
        return t.skip(NO_DATABASE)
    t.music()
    h = t.health()
    act = t.menu("database")
    if act != ACT_DATABASE:
        # low memory: the menus come from free heap only
        msgs = t.msgs()
        if any("the database" in text for kind, text in msgs if kind == "yesno"):
            t.home()
            return f"refused: not enough memory while music plays (free {h.num('free')})"
        # no buffer for a commit (no dircache or ramcache, playback holds the
        # heap): tagcache delays it to the next boot, upstream's design
        if ("splash", DB_COMMIT_DELAYED) in msgs:
            t.home()
            if DB_NOCOMMIT in ls_entries(t.sh("ls /.rockbox")):
                t.fail(f"/.rockbox/{DB_NOCOMMIT}: no database commit ever runs "
                       "(db_commit.rock's Auto commit)")
                return None
            return f"refused: the database commit waits for a reboot (free {h.num('free')})"
        # a card whose database was never built: upstream's yes/no, whose
        # Yes builds it in the foreground and returns to the main menu
        if any(kind == "yesno" and text.startswith(DB_NOT_READY) for kind, text in msgs):
            t.home()
            return "first visit: the card's database was not built yet"
        t.menu_fail(f"main menu -> Database gave activity {act}, "
                    f"free {t.health().num('free')}")
        t.home()
        return None
    depth = t.rng.randint(1, 3)
    t.keys("D 300 " * t.rng.randint(0, 3) + "S 2500 " * depth)
    if not t.home():
        t.fail(f"depth {depth}: Home did not leave the database")
        return None
    act = t.menu("database")
    t.keys("1500")
    if act != ACT_DATABASE or t.health().num("ui_age") > 10:
        t.fail(f"depth {depth}: second visit: activity {act}")
    t.home()
    t.check_health(h)
    return f"depth {depth}"


@rockbox_scenario("db", area="db", weight=4)
def db(t: RockboxTorture) -> str:
    """The database browsed while playing; sometimes a foreground update
    (stops playback and holds the UI until done)"""
    if "database" not in t.main_menu:
        return t.skip(NO_DATABASE)
    h = t.health()
    t.sh(f"play {PROBE}")
    t.keys("L L L L D S 1000 D S 1000 S 2000 L L L L")
    time.sleep(5)
    h = t.check_health(h)
    if t.rng.random() >= 0.2:
        return "browse during playback"
    t.sh("db update")
    time.sleep(5)
    for _ in range(60):
        if not t.health().num("db"):
            break
        time.sleep(5)
    else:
        t.fail("db update: still building after 5 min")
    t.check_health(h)
    return "browse during playback, db update"


def save_settings(t: RockboxTorture) -> None:
    """The settings saved once a run (t_base.cfg), for the steps whose keys
    may change them to put back after (restore)"""
    if not t.cfg_saved:
        t.sh(f"cfgsave {t.card_path('t_base.cfg')}")
        t.cfg_saved = True


def restore(t: RockboxTorture) -> None:
    """Home, and the settings saved (save_settings) loaded again: a value
    the step's keys selected undone"""
    if not t.home():
        t.fail("Home did not get back")
    t.sh(f"cfg {t.card_path('t_base.cfg')}")
    time.sleep(3)


@rockbox_scenario("crawl", area="ui", weight=16)
def crawl(t: RockboxTorture) -> str | None:
    """One step of exploring the UI graph (Coverage): to the node whose keys
    are least tried, its least-tried key (sometimes one more), the activity
    it led to recorded, then Home must get back. Music plays throughout (FM
    and Recording stop it); settings the keys change are restored after."""
    nodes = [n for n in t.menu_tree() if not CRAWL_SKIP.search(n.name)]
    if not nodes:
        t.fail("no menu tree")
        return None
    nodes.append(MenuNode("wps", "W", "Now Playing"))
    cov = t.coverage
    least = min(cov.tried(f"{n.path} {n.name}") for n in nodes)
    n = t.rng.choice([n for n in nodes if cov.tried(f"{n.path} {n.name}") == least])
    node = cov.node(f"{n.path} {n.name}", n.kind)
    save_settings(t)                    # restored after every step
    t.music()
    h = t.health()
    if n.path == "wps":
        t.sh("wps")
        time.sleep(1.5)
    else:
        if not t.home():
            t.fail(f"{n.name}: Home did not reach the main menu first")
            return None
        t.walk_to(n.path, 3000)
    act = t.health().num("act")
    node["visits"] += 1
    if act not in node["acts"]:
        node["acts"].append(act)
    edges = node["edges"]
    k1 = min(CRAWL_KEYS, key=lambda k: (edges.get(k, {}).get("n", 0), t.rng.random()))
    presses = [k1] + ([t.rng.choice(CRAWL_KEYS)] if t.rng.random() < 0.3 else [])
    t.keys(" ".join(f"{k} 1200" for k in presses))
    to = t.health().num("act")
    e = edges.setdefault(k1, {"n": 0, "to": []})
    e["n"] += 1
    if len(presses) == 1 and to not in e["to"]:
        e["to"].append(to)
    cov.save()
    what = f"{n.path} {n.kind} {n.name}: {' '.join(presses)} -> act {to}"
    if not t.home():
        t.fail("Home did not get back")
    t.check_health(h)
    t.sh(f"cfg {t.card_path('t_base.cfg')}")      # undo settings the keys changed
    time.sleep(3)
    return what


@rockbox_scenario("homeonce", area="ui", weight=6, needs={HOME_ANYWHERE})
def homeonce(t: RockboxTorture) -> str | None:
    """A random menu tree item opened as crawl opens it, then Home pressed
    once must give the main menu (home() would try Back presses after): a
    screen a menu opens that only goes back (a setting's choices, an info
    list, the EQ) fails. A plugin's screens (its keys are its own) and a
    question are left out."""
    nodes = [n for n in t.menu_tree() if not CRAWL_SKIP.search(n.name)]
    if not nodes:
        t.fail("no menu tree")
        return None
    n = t.rng.choice(nodes)
    save_settings(t)
    t.music()
    if not t.home():
        t.fail(f"{n.name}: Home did not reach the main menu first")
        return None
    t.walk_to(n.path, 3000)
    act = t.health().num("act")
    what = f"{n.path} {n.kind} {n.name}: act {act}"
    if act == ACT_PLUGIN or any(kind == "yesno" for kind, _ in t.msgs()):
        what += ", left out"
    else:
        t.keys("UL 1500")
        if (after := t.health().num("act")) != ACT_MAINMENU:
            t.fail(f"{what}: one Home left act {after} ({t.screen('home')})")
    restore(t)                          # and a value the walk selected undone
    return what


@rockbox_scenario("powerlock", area="ui", weight=2, needs={POWER_LOCK})
def powerlock(t: RockboxTorture) -> str | None:
    """Power as a phone's: a tap locks the keys and puts the screen out, the
    next press unlocks and lights it on the same screen; a key while locked
    changes nothing. Skips a build whose health has no locked/lit (one
    without HAVE_KEYLOCK_SCREEN_OFF)."""
    h = t.health()
    if "locked" not in h.fields or "lit" not in h.fields:
        return "skipped: no locked/lit in health (no Power lock in this build)"
    if h.num("locked"):                 # a step before left it locked
        t.sh(f"keys {t.power_key} 1000")
    if not t.health().num("lit"):       # on a dark screen Power only lights it
        t.sh(f"keys {t.power_key} 1000")
    act = t.health().num("act")
    t.sh(f"keys {t.power_key} 1000")
    h = t.health()
    if (h.num("locked"), h.num("lit")) != (1, 0):
        t.fail(f"Power's tap: locked {h.num('locked')} lit {h.num('lit')}, not locked and dark")
        return None
    t.keys(f"{t.locked_key} 500")       # locked: no move, no light
    h = t.health()
    if (h.num("locked"), h.num("act")) != (1, act):
        t.fail(f"a key while locked: locked {h.num('locked')} act {h.num('act')} (was {act})")
    t.sh(f"keys {t.power_key} 1000")
    h = t.health()
    if (h.num("locked"), h.num("lit"), h.num("act")) != (0, 1, act):
        t.fail(f"Power again: locked {h.num('locked')} lit {h.num('lit')} act {h.num('act')}, "
               f"not unlocked and lit on act {act}")
    return f"act {act}; {powerlock_in_game(t)}"


def powerlock_in_game(t: RockboxTorture) -> str:
    """The lock in a game whose backlight timeout is "always on" (Rockblox):
    a key while locked leaves the screen out. It lit it, and nothing then
    put it out again: a lit game that ignored every key until Power (T28M
    12/17). `lit` is the light itself (backlight_is_shown()), which
    is_backlight_on() is not under that timeout"""
    t.run_plugin(f"{ROCKS}/games/rockblox.rock")
    time.sleep(2)
    if not t.in_plugin():
        return "in game: skipped (Rockblox did not start)"
    try:
        if not t.health().num("lit"):
            t.sh(f"keys {t.power_key} 1000")
        t.sh(f"keys {t.power_key} 1000")
        h = t.health()
        if (h.num("locked"), h.num("lit")) != (1, 0):
            t.fail(f"in game, Power's tap: locked {h.num('locked')} lit {h.num('lit')}, "
                   "not locked and dark")
            return "in game: failed"
        t.keys(f"{t.locked_key} 500")
        time.sleep(1)
        h = t.health()
        if (h.num("locked"), h.num("lit")) != (1, 0):
            t.fail(f"in game, a key while locked: locked {h.num('locked')} lit {h.num('lit')}, "
                   "not locked and dark")
            return "in game: failed"
        t.sh(f"keys {t.power_key} 1000")
        h = t.health()
        if (h.num("locked"), h.num("lit")) != (0, 1):
            t.fail(f"in game, Power again: locked {h.num('locked')} lit {h.num('lit')}, "
                   "not unlocked and lit")
            return "in game: failed"
        return "in game: dark while locked"
    finally:
        if t.health().num("locked"):
            t.sh(f"keys {t.power_key} 1000")
        t.ready_to_play()


@rockbox_scenario("sleep", area="lcd", weight=4, needs={LCD_GATE})
def sleep(t: RockboxTorture) -> str:
    """LCD sleep (the controller's clock gated) and wake by a key, sometimes
    with settings loaded while asleep"""
    t.music()
    h = t.health()
    t.sh(f"cfg {t.card_path('t_sleep.cfg')}")
    time.sleep(9)
    asleep = not t.gate_on()
    again = t.rng.random() < 0.5
    if again:
        t.sh(f"cfg {t.card_path('t_sleep.cfg')}")      # settings applied while asleep
        time.sleep(1)
    t.keys("D 1500")
    awake = t.gate_on()
    t.sh(f"cfg {t.card_path('t_wake.cfg')}")
    if not asleep or not awake:
        t.fail(f"clock gate: asleep {asleep}, awake {awake}")
    t.check_health(h)
    return "sleep/wake" + (", settings loaded asleep" if again else "")


@rockbox_scenario("amp", area="audio", weight=1, needs={AMP})
def amp(t: RockboxTorture) -> str:
    """The speaker's amplifier with the speaker setting on and the volume at
    its floor (nothing heard): on while the tone plays, still on just after
    the stop (the mixer's silence, then a second's grace for skips and
    beeps), off AMP_OFF_S later: idle it hisses and draws power. "Auto" goes
    back with `set`, saved at once: a `cfg` saves when the card next idles,
    which a return straight after loses (the speaker then stayed on over
    the headphones at every later boot)."""
    with t.wired():
        h = t.health()
        t.sh(f"vol {VOLUME_FLOOR_DB}")
        t.sh(f"cfg {t.card_path('t_spkon.cfg')}")
        try:
            t.sh(f"play {t.tone}")
            time.sleep(1.5)
            started = t.playing().path == t.tone
            playing = t.amp_on()
            t.sh("stop")
            grace = t.amp_on()
            time.sleep(AMP_OFF_S)
            idle = t.amp_on()
        finally:
            t.sh(f"cfg {t.card_path('t_spkauto.cfg')}")
            t.sh("set speaker mode: auto")
            t.sh(f"vol {t.volume_db}")
    what = f"amplifier: playing {playing}, just stopped {grace}, {AMP_OFF_S:g} s later {idle}"
    if not started:
        t.fail("the tone did not start")
    elif not playing or not grace or idle:
        t.fail(what)
    t.check_health(h)
    return what


# ---------------------------------------------------------------- recording and radio

@rockbox_scenario("record", area="record", weight=8, needs={RECORDING})
def record(t: RockboxTorture) -> str:
    """dev `rec`: a random format, source (FM where the player tunes without
    its screen, FM_TUNE) and channels, sometimes MP3 pre-recording; no
    pcmrec warnings, the time asked recorded, the file readable. A refusal
    for want of heap is a note."""
    fmt = t.rng.choice(["wav", "aiff", "wv", "mp3"])
    src = t.rng.choice(["fm", "fm", "mic"] if FM_TUNE in t.features else ["mic"])
    chans = "mono" if src == "mic" or t.rng.random() < 0.3 else "stereo"
    secs = t.rng.randint(5, 25)
    pre = t.rng.choice([0, 0, 2, 3]) if fmt == "mp3" else 0
    what = f"{secs}s {src} {chans} {fmt} pre {pre}"
    t.home()                            # not from a Recording screen monkey left recording
    t.sh("stop")
    if src == "fm":
        t.fm_tune(t.rng.choice(FM_KHZ))
    h = t.health()
    out = t.sh(f"rec {secs} t_rec {src} {chans} {fmt} {pre}", timeout=secs + pre + 60)
    rec = [int(m[1]) for ln in out if (m := re.search(r"rec: (\d+) ms recorded", ln))]
    want = (secs + pre) * 1000
    if any("not enough memory" in ln for ln in out):
        t.note(f"refused: not enough memory (free {h.num('free')})")
    elif warn := [ln for ln in out if "warnings" in ln]:
        t.fail(warn[0])
    elif not rec or abs(rec[0] - want) > 1500:
        why = [ln for ln in out if ln.startswith("rec")][:3] or out[-3:]
        t.fail(f"recorded {rec[:1]} ms, wanted {want}: {' | '.join(why)}")
    else:
        meta = " ".join(t.sh(f"meta {t.card_path(f't_rec.{fmt}')}", timeout=60))
        m = re.search(r"meta: 1 in \d+ ms: length (\d+) ms", meta)
        if not m or abs(int(m[1]) - rec[0]) > 1500:
            t.fail(f"file: {meta[:120]}")
        what += f", {rec[0]} ms"
    t.sh(f"rm {t.card_path(f't_rec.{fmt}')}")
    if src == "fm":
        t.fm_tune(None)
    t.check_health(h)
    return what


@rockbox_scenario("recui", area="record", weight=4, needs={RECORDING})
def recui(t: RockboxTorture) -> str | None:
    """The recording screen through the main menu: start, record, stop,
    leave; a new file in /recordings"""
    # names, not lines: a log line inside the reply hid a new file (fix5 170)
    before = len(ls_entries(t.sh(f"ls {RECORDINGS}")))
    h = t.health()
    act = t.menu("recording")
    if act != ACT_RECORDING:
        if t.heap_refused():
            return f"refused: not enough memory (free {h.num('free')})"
        t.menu_fail(f"main menu -> Recording gave activity {act}")
        return None
    secs = t.rng.randint(3, 15)
    t.keys(f"S {secs * 1000} L+ 1500 L+ 1500")
    time.sleep(2)
    after = len(ls_entries(t.sh(f"ls {RECORDINGS}")))
    if after <= before:
        t.fail(f"no new file ({before} -> {after} entries)")
    if not t.home():                    # left open, it fails every later play
        t.fail("Home did not leave the recording screen")
    # the recording screen drops the health thread's UI ping: no hang
    t.check_health(h, ignore=("ui_late",))
    return f"{secs}s"


@rockbox_scenario("fmui", area="fm", weight=4, needs={FM_RADIO})
def fmui(t: RockboxTorture) -> str | None:
    """The FM radio screen through the main menu: decline a first-run
    autoscan, seek, step, leave by Home"""
    t.sh("stop")
    h = t.health()
    act = t.menu("fm")
    if act != ACT_FM:
        t.menu_fail(f"main menu -> FM Radio gave activity {act}")
        t.home()
        return None
    t.keys("L 800 R+ 3000 R 800 L 800 " + "500 " * t.rng.randint(2, 10), playing=True)
    time.sleep(t.rng.uniform(3, 10))
    if not t.home():
        t.fail("Home did not leave the radio screen")
    t.check_health(h)
    return "radio screen"


# homedeep's screens by their menu tree names: System's (two with loops of
# their own; Credits and Legal Notices, plugins) and the database's folder
# picker, a plugin (TS28 long1 299, 371). Plugins a menu doesn't open as a
# screen of its own (games) leave Home out: the user's choice
HOMEDEEP_NAMED = {"info": "Rockbox Info", "credits": "Credits", "runtime": "Running Time",
                  "legal": "Legal Notices", "dirs": "Select directories to scan"}
HOMEDEEP_LIST_S = 60        # the folder picker reads the card's folders before its list
# Debug's screens with key loops of their own (TS28 long1 337: View
# battery), in Debug's own list, which the menu tree doesn't hold
HOMEDEEP_DEBUG = {"dbgbuf": "View buffering thread", "battery": "View battery"}
HOMEDEEP_DEBUG_MENU = "Debug"           # "Debug (Keep Out!)": the tree's name starts so
HOMEDEEP = ("fm", "recording", "viewer", "track", *HOMEDEEP_NAMED, *HOMEDEEP_DEBUG)


@rockbox_scenario("homedeep", area="ui", weight=4, needs={HOME_ANYWHERE})
def homedeep(t: RockboxTorture) -> str | None:
    """One Home in a screen with its own loop, or in a menu it opened, must
    give the main menu: the radio's menu, the recording screen's, the
    playlist viewer opened from Now Playing's context menu (whose result
    that menu drops), a track's menu in it, System's screens, the folder
    picker and Debug's screens with loops of their own (Credits, View
    battery and the picker took no Home: TS28 torture long1 299, 337,
    371). These screens once dropped the menu's way home, so Home closed
    only the menu. A question Home's way out asks is answered No."""
    where = t.rng.choice(HOMEDEEP)
    h = t.health()
    if where in HOMEDEEP_NAMED or where in HOMEDEEP_DEBUG:
        name = HOMEDEEP_NAMED.get(where, HOMEDEEP_DEBUG_MENU)
        if not (node := next((n for n in t.menu_tree() if n.name == name or (
                name == HOMEDEEP_DEBUG_MENU and n.name.startswith(name))), None)):
            return t.skip(f"no {name} in the menu tree")
        if not t.home():
            t.fail("Home did not reach the main menu first")
            return None
        t.walk_to(node.path, 3000)
        if item := HOMEDEEP_DEBUG.get(where):
            if (s := t.selection()) is None or not t.down_to(s, item):
                t.home()
                return t.skip(f"no {item} in Debug's list")
            t.keys("S 3000")
        end = time.monotonic() + HOMEDEEP_LIST_S
        while (where == "dirs" and (s := t.selection()) and same_item(s.item, name)
               and time.monotonic() < end):
            time.sleep(1)                       # its list not drawn yet
    elif where in ("fm", "recording"):
        t.sh("stop")
        want = ACT_FM if where == "fm" else ACT_RECORDING
        if (act := t.menu(where)) != want:
            if t.heap_refused():
                return f"{where}: refused, not enough memory"
            t.menu_fail(f"main menu -> {where} gave activity {act}")
            t.home()
            return None
        if where == "fm" and any(kind == "yesno" for kind, _ in t.msgs()):
            t.keys("L 800", playing=True)       # no presets: decline the first autoscan
    else:
        if not t.home():                        # the shell's Now Playing opens over what is up
            t.fail("Home did not reach the main menu first")
            return None
        t.music()
        t.sh("wps")
        time.sleep(1)
        t.keys("S+ 1500", playing=True)         # the context menu
        t.keys("S 1200 S 2500")                 # Current Playlist > View
        if (act := t.health().num("act")) != ACT_VIEWER:
            t.menu_fail(f"Now Playing's context menu -> the playlist gave activity {act}")
            t.home()
            return None
    if where in ("fm", "recording", "track"):   # its menu: a list drawn
        before = t.selection()
        t.keys("S+ 1500", playing=where == "fm")
        after = t.selection()
        if before and after and after.draws == before.draws:
            t.home()
            return f"{where}: its menu did not open"
    asked = sum(kind == "yesno" for kind, _ in t.msgs())
    t.keys("UL 1500")
    if sum(kind == "yesno" for kind, _ in t.msgs()) > asked:
        # a question on the way out (the radio's changed presets: "Save
        # Changes?", TS28 night1210c 287): No, and Home goes on
        t.keys("L 800", playing=where == "fm")
    if (act := t.health().num("act")) != ACT_MAINMENU:
        t.fail(f"{where}: one Home left act {act} ({t.screen('home')})")
    if not t.home():
        t.fail("Home did not get back")
    # the recording screen drops the health thread's UI ping: no hang
    t.check_health(h, ignore=("ui_late",))
    return where


# ---------------------------------------------------------------- Back, and the edges' swipes

BACKDEEP_LEVELS = 2         # backdeep's tree items: this many levels down or more
SWIPE_WAIT_MS = 2500        # a swipe let go: the rest of its slide (a spring, up to
                            # 1 s; transition.c) and the screen it gave drawn
# The swipes' screens inside a function item's own menu, which `menutree`
# doesn't walk into (as backdeep reaches Debug's): the item, and the entry in
# its list that opens the screen. Set Time/Date (screens.c set_time_screen(),
# the alarm's too) took no swipe back before gesture-fixes.
SWIPE_INNER = {"Time & Date": "Set Time/Date"}
HOME_PULLED_P = 0.25        # homeswipe's steps that pull Now Playing down first
HOME_SLOW_P = 0.25          # ...that drag up slowly from the bottom first (a scroll)
PULL_SHORT_P = 0.25         # pullreturn's steps whose pull is let go short
VIDEO_STROKE_P = 0.5        # video's steps that leave it by an edge's stroke
VIDEO_HOLD_S = 25           # videohold's finger: past the watchdog's 20 s heartbeat
# a build whose plugins have the core's edge tests (plugin API 288): the
# Video Player takes Home and Back from the edges as the core does
PLUGIN_EDGES_SYMBOL = "transition_arrived_moving"
SWIPE_INNER_P = 0.125       # the share of the swipes' steps that open one, where there is one
# The menu tree's items that open the keyboard for a name to save under
# (settings_save_config(): Save .cfg File, Save EQ Preset; CRAWL_SKIP drops
# the sound's and the theme's): a pull from the top does nothing there, by
# design (keyboard.c)
KEYBOARD_ITEMS = re.compile(r"(?i)^save\b")
# pullreturn: the touchscreen's calibration, whose touches are raw: a pull
# there leaves it and gives Now Playing as a key does, not over it
# (screens.c get_sample())
CALIBRATE_ITEM = "Calibrate"
# backswipe: the settings a screen of its own sets as it is touched, by the
# menu tree's name for its item (a swipe in from the left that crossed a
# slider set it: the graphical EQ's band gains before gesture-fixes). A
# setting's choices set that setting (touched_settings()).
EQ_FILTERS = tuple(f"eq filter {i}" for i in range(10))     # EQ_NUM_BANDS
TOUCHED_SETTINGS: dict[str, tuple[str, ...]] = {
    "Graphical EQ": EQ_FILTERS,
    "Primary Colour": ("line selector start color",),
    "Secondary Colour": ("line selector end color",),
    "Text Colour": ("line selector text color",),
    "Line Separator Colour": ("list separator color",),
    "Background Colour": ("background color",),
    "Foreground Colour": ("foreground color",),
}


@dataclass(frozen=True)
class Opened:
    """What a Select opened from the list on screen (open_selected)"""
    act: int                # the activity after
    parent: Sel | None      # the list it was selected in (None: a build without `sel`)
    shown: Sel | None       # the list drawn last after it

    @property
    def own_screen(self) -> bool:
        """It drew no list: a screen of its own (the EQ, a keyboard, the
        radio), with `sel` still on the list it was opened from"""
        p, s = self.parent, self.shown
        return p is not None and s is not None and s.draws == p.draws

    @property
    def nothing(self) -> bool:
        """Its list drawn again: it opened nothing to go back from (a
        splash, a value changed in place: "Bluetooth: On" for Off, items
        shown or hidden by it, or an action that renames its item: "Start
        Sleep Timer" became "Cancel Sleep Timer", t28m-d-night1 backswipe
        204). With the lists' addresses, the same list under the same
        title: a setting's choices titled as their menu are a list of their
        own (TS28 long1212 backdeep 80, Car Adapter Mode's in its menu),
        and an item that hid itself moved the selection in the same one
        (backonce 3365, Bluetooth's Disconnect). Without, the item still
        selected, or renamed in a list of the same size."""
        p, s = self.parent, self.shown
        if p is None or s is None or s.draws == p.draws or s.title != p.title:
            return False
        if p.list is not None and s.list is not None:
            return s.list == p.list
        return s.index == p.index and (same_item(s.item, p.item) or s.count == p.count)


def open_selected(t: RockboxTorture) -> Opened:
    """Select on the list's selected item: what it opened"""
    parent = t.selection()
    t.keys("S 3000")
    act = t.health().num("act")
    return Opened(act, parent, t.selection())


def open_item(t: RockboxTorture, n: MenuNode) -> Opened | None:
    """N opened from the main menu as homeonce opens it, music playing and
    the settings saved first (restore() puts them back); None if Home did
    not reach the main menu first"""
    save_settings(t)
    t.music()
    if not t.home():
        t.fail(f"{n.name}: Home did not reach the main menu first")
        return None
    t.walk_onto(n.path)
    return open_selected(t)


def left_out(t: RockboxTorture, o: Opened, *, nothing: bool, playing: bool = False) -> str:
    """Why the step judges no Back or Home from O ("": it judges): a
    plugin's screens (its keys are its own) and a question, as homeonce;
    unless PLAYING, Now Playing and the radio (a pad's Left skips or tunes
    there); unless NOTHING, an item that opened nothing"""
    if o.act == ACT_PLUGIN:
        return "a plugin"
    if any(kind == "yesno" for kind, _ in t.msgs()):
        return "a question"
    if o.act in (ACT_WPS, ACT_FM) and not playing:
        return f"{ACT_NAMES[o.act]}, a playing screen"
    if not nothing and o.nothing:
        return "it opened nothing"
    return ""


def press_back(t: RockboxTorture, o: Opened) -> str:
    """One Back from O's screen, by Left: the presses, for the step's text.
    A screen of its own that drew nothing for the tap gets a held Left: on
    the pads (keymap-yp3.c) a tap steps a value down in the EQ, the colour
    chooser, the recording screen and the keyboard, and the hold is Back. A
    player whose held Left is its tap has one Back. The recording screen
    draws its list again for the tap's step (its gain: TS17 laptop night
    1211 step 742), so it gets the held Left alone."""
    held = t.player_keys("L*") != t.player_keys("L")
    if o.act == ACT_RECORDING and held:
        t.keys("L* 1500")
        return "Left held"
    t.keys("L 1500")
    if not o.own_screen or not held:
        return "Left"
    if (s := t.selection()) is None or (o.shown is not None and s.draws != o.shown.draws):
        return "Left"
    t.keys("L* 1500")
    return "Left, then Left held"


def back_landed(t: RockboxTorture, name: str, kind: str, since: Sel | None,
                what: str) -> Sel | None:
    """After a Back, the list on screen must have NAME selected and be drawn
    since SINCE (the list as read before the Back: a screen of its own
    leaves its opener's in `sel`). The list as read; None when the step
    failed, or on a build without `sel` (trusted, with a note)."""
    s = t.selection()
    if s is None:
        t.note("a build without `sel`: trusted")
        return None
    if since is not None and s.draws == since.draws:
        t.fail(f"{what}: no list drawn after it ({t.screen('back')})")
        return None
    if not same_item(s.item, name[:SEL_ITEM_MAX], kind):
        t.fail(f"{what}: {s.item!r} selected after it, not {name!r} ({t.screen('back')})")
        return None
    return s


def back_from_inside(t: RockboxTorture, o: Opened, name: str, kind: str) -> str:
    """After the first Back from O's screen, opened from the item NAME (of
    KIND): an item that reopens a place inside its own list, as the
    playlist catalog reopens the playlist viewed last (TS28 long1212
    backonce 6191: Playlists gave "Stress test.m3u8", whose Back gave the
    catalog, "Playlists"), has that list on screen, titled with its name:
    one more Back leaves it. The extra press for the step's text ("": none)"""
    s = t.selection()
    if (s is None or o.shown is None or s.draws == o.shown.draws
            or not same_item(s.title, name[:SEL_TITLE_MAX], kind)
            or same_item(o.shown.title, name[:SEL_TITLE_MAX], kind)
            or same_item(s.item, name[:SEL_ITEM_MAX], kind)):
        return ""
    t.keys("L 1500")
    return ", then Left (it had reopened a place inside it)"


@rockbox_scenario("backonce", area="ui", weight=6)
def backonce(t: RockboxTorture) -> str | None:
    """A random menu tree item opened as homeonce opens it, then one Back
    must give the list it was opened from with that item selected: a Back
    that went two levels up, stayed put or lost the selection fails. Left
    out: what homeonce leaves out (a plugin, a question), Now Playing and
    the radio, and an item that opened nothing. Settings put back after."""
    nodes = [n for n in t.menu_tree() if not CRAWL_SKIP.search(n.name)]
    if not nodes:
        t.fail("no menu tree")
        return None
    n = t.rng.choice(nodes)
    if (o := open_item(t, n)) is None:
        return None
    what = f"{n.path} {n.kind} {n.name}: act {o.act}"
    if why := left_out(t, o, nothing=False):
        what += f", left out: {why}"
    else:
        what += f", Back by {press_back(t, o)}"
        what += back_from_inside(t, o, n.name, n.kind)
        back_landed(t, n.name, n.kind, o.shown, what)
    restore(t)
    return what


@rockbox_scenario("backdeep", area="ui", weight=4)
def backdeep(t: RockboxTorture) -> str | None:
    """A menu tree item BACKDEEP_LEVELS or more down, or one of Debug's
    screens with loops of their own (homedeep's), opened; then Back after
    Back to the main menu, each landing exactly one level up: the list it
    was opened from on screen with the item that opened it selected. A Back
    that skipped a level, stayed put or lost the selection fails. Left out
    as in backonce, but an item that opened nothing starts from its list."""
    tree = t.menu_tree()
    paths = {n.path: n for n in tree}

    def ancestors(n: MenuNode) -> list[MenuNode | None]:
        steps = n.path.split(".")
        return [paths.get(".".join(steps[:i])) for i in range(len(steps) - 1, 0, -1)]

    nodes = [n for n in tree if n.path.count(".") >= BACKDEEP_LEVELS - 1
             and not CRAWL_SKIP.search(n.name) and None not in ancestors(n)]
    if not nodes:
        return t.skip(f"no menu tree item {BACKDEEP_LEVELS} levels down")
    debug = next((n for n in nodes if n.name.startswith(HOMEDEEP_DEBUG_MENU)), None)
    where = t.rng.choice(("tree", "tree", *HOMEDEEP_DEBUG) if debug else ("tree",))
    if where == "tree" or not debug:
        n = t.rng.choice(nodes)
        if (o := open_item(t, n)) is None:
            return None
        label, chain = f"{n.path} {n.kind} {n.name}", [(n.name, n.kind)]
    else:
        n, item = debug, HOMEDEEP_DEBUG[where]
        if open_item(t, n) is None:
            return None
        if (s := t.selection()) is None or not t.down_to(s, item):
            restore(t)
            return t.skip(f"no {item} in Debug's list")
        o = open_selected(t)
        label, chain = f"{n.path} {n.kind} {n.name} > {item}", [(item, ""), (n.name, n.kind)]
    chain += [(m.name, m.kind) for m in ancestors(n) if m]
    what = f"{label}: act {o.act}"
    if why := left_out(t, o, nothing=True):
        restore(t)
        return f"{what}, left out: {why}"
    if o.nothing:
        chain = chain[1:]               # still in its list: the first Back leaves that
        what += ", it opened nothing"
    since = o.shown
    for i, (name, kind) in enumerate(chain, 1):
        if i == 1 and not o.nothing:
            keys = press_back(t, o) + back_from_inside(t, o, name, kind)
        else:
            t.keys("L 1500")
            keys = "Left"
        if (since := back_landed(t, name, kind, since, f"{what}: Back {i} ({keys})")) is None:
            break
    else:
        if (act := t.health().num("act")) != ACT_MAINMENU:
            t.fail(f"{what}: {len(chain)} Backs left act {act}, not the main menu "
                   f"({t.screen('back')})")
    restore(t)
    return f"{what}, {len(chain)} Backs"


def gesture_transitions(t: RockboxTorture) -> str:
    """Screen Transitions on or off for the step, at random (the settings
    saved first: restore() puts the run's back): the step's text"""
    save_settings(t)
    drawn = t.rng.random() < 0.5
    t.sh(f"cfg {t.card_path('t_anim.cfg' if drawn else 't_noanim.cfg')}")
    return "drawn (Screen Transitions on)" if drawn else "undrawn (Screen Transitions off)"


def swipe_left_out(t: RockboxTorture, o: Opened, *, nothing: bool, playing: bool) -> str:
    """Why a swipe step judges nothing from O ("": it judges): left_out's,
    and the recording screen, whose edges are its own (its context gets no
    edges' swipes, sb_touch_to_button(), and recording.c takes no swipe
    back). Other screens of their own take the swipes since gesture-fixes:
    the EQ, the colour picker, the keyboard, Set Time. PLAYING: Now Playing
    and the radio are judged too (left_out's)."""
    if why := left_out(t, o, nothing=nothing, playing=playing):
        return why
    return "the recording screen, whose edges are its own" if o.act == ACT_RECORDING else ""


def touched_settings(name: str, kind: str, o: Opened) -> tuple[str, ...]:
    """The settings, by config name, that the screen O opened from the item
    NAME (of KIND) sets as it is touched: a setting's choices that setting
    (the menu tree's name runs on into its config name after the text its
    list shows, "Precut eq precut"), a screen of its own TOUCHED_SETTINGS'"""
    shown = o.parent.item if o.parent else ""
    if kind == "S" and shown and name.startswith(shown + " "):
        return (name[len(shown) + 1:],)
    return TOUCHED_SETTINGS.get(name, ())


def read_settings(t: RockboxTorture, names: Iterable[str]) -> dict[str, str]:
    """NAMES' values on the player (`set NAME`), of those it has"""
    return {name: value for name in names
            if (value := parse_setting(t.sh(f"set {name}"), name)) is not None}


def swipe_step(t: RockboxTorture, swipe: Callable[[str, str, str, Opened], str], *,
               nothing: bool, playing: bool = False) -> str | None:
    """The swipes' step: Screen Transitions on or off at random
    (gesture_transitions), then a random menu tree item opened as open_item
    opens it, or in SWIPE_INNER_P of the steps a screen inside one's own
    menu (SWIPE_INNER). Unless swipe_left_out() leaves it out (NOTHING and
    PLAYING as left_out's), SWIPE(the step's text, the opened item's name and kind as
    its list shows them, what it opened) swipes, judges and gives the
    step's text. The settings put back after."""
    nodes = [n for n in t.menu_tree() if not CRAWL_SKIP.search(n.name)]
    if not nodes:
        t.fail("no menu tree")
        return None
    inner = [n for n in nodes if n.name in SWIPE_INNER]
    deep = bool(inner) and t.rng.random() < SWIPE_INNER_P
    n = t.rng.choice(inner if deep else nodes)
    how = gesture_transitions(t)
    if (o := open_item(t, n)) is None:
        restore(t)
        return how
    name, kind, label = n.name, n.kind, f"{n.path} {n.kind} {n.name}"
    if deep:
        name, kind = SWIPE_INNER[n.name], ""
        label += f" > {name}"
        if (s := t.selection()) is None or not t.down_to(s, name):
            restore(t)
            return t.skip(f"{how}; no {name} in {n.name}'s list")
        o = open_selected(t)
    what = f"{how}; {label}: act {o.act}"
    if why := swipe_left_out(t, o, nothing=nothing, playing=playing):
        what += f", left out: {why}"
    else:
        what = swipe(what, name, kind, o)
    restore(t)
    return what


@rockbox_scenario("homeswipe", area="ui", weight=4, needs={TOUCH_GESTURES, HOME_ANYWHERE})
def homeswipe(t: RockboxTorture) -> str | None:
    """homeonce with the swipe up from the bottom edge (home_swipe) for its
    Home, drawn along with the finger or not (Screen Transitions on or off,
    at random), from a list or a screen of its own (swipe_step), Now
    Playing and the radio among them, or from Now Playing pulled down over
    one (HOME_PULLED_P, while music plays; pull_down): it must give the
    main menu, on every screen. A keyboard that typed the key under the
    release stays, and fails. In HOME_SLOW_P of the steps on a list, the
    same stroke drawn slowly first (over a second: a scroll from the last
    rows, which starts from rest) must not: the list's, not Home. Left
    out: the recording screen (swipe_left_out)."""

    def home(what: str, name: str, _kind: str, o: Opened) -> str:
        if t.rng.random() < HOME_SLOW_P and not o.own_screen and \
                o.act not in (ACT_WPS, ACT_FM, ACT_PLUGIN):
            t.keys(f"{t.home_swipe}+ {SWIPE_WAIT_MS}")
            if (after := t.health().num("act")) == ACT_MAINMENU:
                t.fail(f"{what}: the slow drag up from the bottom went Home "
                       f"({t.screen('slowup')})")
                return what
            what += ", a slow drag up first (stayed)"
        if t.rng.random() < HOME_PULLED_P and not is_keyboard(name, o) and \
                o.act not in (ACT_WPS, ACT_FM) and \
                t.health().num("audio") in (AUDIO_PLAYING, AUDIO_PAUSED):
            if (end := pull_down(t, what)) is not None:
                return end
            what += ", from Now Playing pulled down over it"
        t.keys(f"{t.home_swipe} {SWIPE_WAIT_MS}")
        if (after := t.health().num("act")) != ACT_MAINMENU:
            t.fail(f"{what}: the swipe up left act {after} ({t.screen('home')})")
        return what

    return swipe_step(t, home, nothing=True, playing=True)


FLICK_UP = 3 / 8            # flick's stroke: this share of the panel up from 3/4 down...
FLICK_S = 0.12              # ...over this long (the key script's `~`, HZ / 8 at HZ 100)
FLICK_WAIT_MS = 3000        # the coast's time to end (2.5 s at most at 8000 dp/s)
FLICK_TOL = 0.2             # the driver's estimate within this share of the stroke's speed
COAST_TOL = 0.15            # a coast's distance within this share of v T / D
FLICK_ROWS = 30             # the folder's least entries: several screens of list
# flick's folder where CODECTEST is shorter (a build with fewer codecs: the
# TS28's 21): empty folders, which Files shows whatever its file filter
FLICK_DIR = "/flick"
FLING_D = 2.3582            # the fling curve's D = ln 0.78 / ln 0.9 (gui/bitmap/list.c)
ANDROID_FC = 4.8647         # Android's deceleration, px/s^2 per dpi (friction 0.015)


def android_coast_px(v: float, dpi: int) -> float:
    """How far Android's fling coasts from V px/s on a DPI panel (the curve
    in gui/bitmap/list.c: T = 0.35 D (0.35 v / fC)^(1 / (D - 1)), S = v T / D)"""
    t = 0.35 * FLING_D * (0.35 * abs(v) / (ANDROID_FC * dpi)) ** (1 / (FLING_D - 1))
    return abs(v) * t / FLING_D


def log_after(before: list[str], after: list[str]) -> list[str]:
    """The lines of the log ring AFTER that came since BEFORE was read (from
    after the last of BEFORE's last line; all of AFTER if that is gone)"""
    if before and before[-1] in after:
        return after[len(after) - after[::-1].index(before[-1]):]
    return after


def flick_folder(t: RockboxTorture) -> tuple[str, list[str]] | None:
    """A folder of FLICK_ROWS entries or more and its entries (no "./",
    "../"): CODECTEST, else FLICK_DIR, made of empty folders the first time
    (`mkfiles DIR 0` makes DIR alone); None if that failed"""
    def entries(d: str) -> list[str]:
        return sorted(e for e in ls_entries(t.sh(f"ls {d}")) if e not in ("./", "../"))
    for d in (CODECTEST, FLICK_DIR):
        if len(files := entries(d)) >= FLICK_ROWS:
            return d, files
    t.sh(f"mkfiles {FLICK_DIR} 0")
    for i in range(FLICK_ROWS + 10):
        t.sh(f"mkfiles {FLICK_DIR}/row{i:02d} 0")
    t.note(f"made {FLICK_DIR}: {FLICK_ROWS + 10} folders ({CODECTEST} is short)")
    files = entries(FLICK_DIR)
    return (FLICK_DIR, files) if len(files) >= FLICK_ROWS else None


@rockbox_scenario("flick", area="ui", weight=3, needs={TOUCH_GESTURES})
def flick(t: RockboxTorture) -> str | None:
    """A long list (Files on CODECTEST) flicked up by a stroke of known
    speed (FLICK_UP of the panel over FLICK_S): the touch driver's estimate
    (the log's "fling V px/s") within FLICK_TOL of the stroke's speed; the
    coast after it ("coast V px/s: S px in T ms") on the fling curve (S = V
    T / D within COAST_TOL, whatever its friction) and, with the build's
    LCD_DPI known (lcd_dpi), at least as far as Android's (the TS28's hands
    session: coasts stopped short). One caught, sprung or ended at an end
    leaves the coast unjudged. The soak's flick judges the rest (catches,
    boosts, springs, frame rates), from the same log lines. Only for a
    build with the fling (touchscreen_fling)."""
    if not image_has(t.image, "touchscreen_fling"):
        return t.skip("the build has no touchscreen_fling")
    if (found := flick_folder(t)) is None:
        return t.skip(f"no folder of {FLICK_ROWS} entries ({CODECTEST}, {FLICK_DIR} not made)")
    folder, files = found
    t.home()
    t.sh(f"browse {folder}/{files[0].rstrip('/')}")
    if t.menu("files") != ACT_FILEBROWSER:
        t.menu_fail(f"Files did not open on {files[0]}")
        return None
    w, h = t.target.lcd.width, t.target.lcd.height
    y0 = h * 3 // 4
    y1 = y0 - round(h * FLICK_UP)
    speed = (y0 - y1) / FLICK_S
    before = t.sh("log")
    t.keys(f"@{w // 2}:{y0}>{w // 2}:{y1}~ {FLICK_WAIT_MS}")
    log = "\n".join(log_after(before, t.sh("log")))
    what = f"{y0 - y1} px up in {FLICK_S * 1000:.0f} ms ({speed:.0f} px/s)"
    if not (flings := FLING.findall(log)):
        t.fail(f"{what}: no fling logged ({t.screen('flick')})")
        return what
    v = abs(int(flings[-1][0]))
    what += f", estimated {v} px/s"
    if abs(v - speed) > FLICK_TOL * speed:
        t.fail(f"{what}: the estimate is off the stroke's speed by more than "
               f"{FLICK_TOL:.0%}")
    coasts = COAST.findall(log)
    if CAUGHT.search(log) or SPRING.search(log) or (coasts and coasts[-1][4]):
        return what + "; the coast caught or sprung at an end (unjudged)"
    if not coasts:
        t.fail(f"{what}: no coast logged")
        return what
    cv, s, ms = abs(int(coasts[-1][0])), abs(int(coasts[-1][1])), int(coasts[-1][2])
    what += f"; coast {s} px in {ms} ms"
    if abs(s - cv * ms / 1000 / FLING_D) > COAST_TOL * s:
        t.fail(f"{what}: off the fling curve (v T / D = {cv * ms / 1000 / FLING_D:.0f} px)")
    if t.lcd_dpi and s < (1 - COAST_TOL) * (floor := android_coast_px(cv, t.lcd_dpi)):
        t.fail(f"{what}: shorter than Android's {floor:.0f} px at {t.lcd_dpi} dpi")
    return what


def other_view(before: Sel, after: Sel) -> str:
    """Why the list AFTER is not scrolled as BEFORE was ("": it is, or a
    build's `sel` without the scroll): the same scroll to the pixel, a row
    shown selected or not alike"""
    if before.at is None or after.at is None or \
            (after.at, after.hidden) == (before.at, before.hidden):
        return ""

    def where(s: Sel) -> str:
        return f"at {s.at} px, " + ("no row selected" if s.hidden else f"{s.item!r} selected")
    return f"the list {where(after)}, not {where(before)}"


@rockbox_scenario("pullclutch", area="ui", weight=3, needs={TOUCH_GESTURES})
def pullclutch(t: RockboxTorture) -> str | None:
    """A long list (flick's folder in Files) scrolled by a slow drag, then
    Now Playing pulled and given up: drawn down from the top edge and back
    up before the finger lifts (the user's "double clutch", 12/16), or
    taken and left by the Back key or the back stroke, at random. The list
    must come back as it was: the same scroll to the pixel and no row shown
    selected where none was (other_view), not re-centred on its selection.
    The tone plays if nothing did (a pull needs a Now Playing), stopped
    after. Only for a build that keeps a list's view (VIEW_SYMBOL)."""
    if not image_has(t.image, VIEW_SYMBOL):
        return t.skip(f"the build has no {VIEW_SYMBOL}")
    if not (m := re.fullmatch(r"@(\d+):(\d+)>\d+:\d+", t.pull_swipe)):
        return t.skip("no pull stroke for this player")
    if (found := flick_folder(t)) is None:
        return t.skip(f"no folder of {FLICK_ROWS} entries ({CODECTEST}, {FLICK_DIR} not made)")
    folder, files = found
    started = t.health().num("audio") not in (AUDIO_PLAYING, AUDIO_PAUSED)
    if started:
        # repeated: the step outlasts the 20 s tone (check1216: it ended
        # before every pull taken)
        t.sh("repeat 1")
        t.sh(f"play {t.tone}")
        time.sleep(1.5)
        if (audio := t.health().num("audio")) != AUDIO_PLAYING:
            t.sh("stop")
            t.sh("repeat 0")
            t.fail(f"the tone did not start (audio {audio}): a pull taken needs music")
            return None
    try:
        return pull_clutched(t, folder, files[0], int(m[1]), int(m[2]))
    finally:
        if started:
            t.sh("stop")
            t.sh("repeat 0")


def pull_clutched(t: RockboxTorture, folder: str, first: str, x: int, y: int) -> str | None:
    """pullclutch's list, its scroll and its pull (from X, Y)"""
    t.home()
    t.sh(f"browse {folder}/{first.rstrip('/')}")
    if t.menu("files") != ACT_FILEBROWSER:
        t.menu_fail(f"Files did not open on {first}")
        return None
    w, h = t.target.lcd.width, t.target.lcd.height
    y0 = h * 3 // 4
    t.keys(f"@{w // 2}:{y0}>{w // 2}:{y0 - h // 3}+ {FLICK_WAIT_MS}")  # slow: a short coast
    if (before := t.selection()) is None:
        t.note("a build without `sel`: trusted")
        return f"{folder} scrolled"
    ways = {"given up": f"@{x}:{y}>{x}:{h // 2}>{x}:{y}+"}
    if t.wps_back_key:
        ways["taken, then the Back key"] = t.wps_back_key
    if t.back_swipe:
        ways["taken, then the back stroke"] = t.back_swipe
    way = t.rng.choice(sorted(ways))
    what = f"{folder} scrolled to {before.at} px; the pull {way}"
    if way != "given up" and (end := pull_down(t, what)) is not None:
        return end
    t.keys(f"{ways[way]} {SWIPE_WAIT_MS}")
    if (act := t.health().num("act")) != ACT_FILEBROWSER:
        t.fail(f"{what}: act {act} after it, not the file browser ({t.screen('pull')})")
    elif (after := t.selection()) is not None and \
            (why := other_selection(before, after) or other_view(before, after)):
        t.fail(f"{what}: {why} ({t.screen('pull')})")
    return what


@rockbox_scenario("backswipe", area="ui", weight=4, needs={TOUCH_GESTURES})
def backswipe(t: RockboxTorture) -> str | None:
    """backonce with the swipe in from the left edge (back_swipe) for its
    Back, drawn along with the finger or not (Screen Transitions on or off,
    at random; on, it is drawn when the screen beneath was kept), from a
    list or a screen of its own (swipe_step). It must land as backonce's
    Back (back_landed: a keyboard that typed the key under the release, or
    an EQ that took it as its slider, stays and fails) and set nothing: the
    settings the screen sets as it is touched (touched_settings(): a
    setting's own, the EQ's bands, a colour) are read before and after, and
    one that changed fails (a swipe taken as a tap on a choice closes the
    choices as Back does). Left out as in homeswipe, and an item that
    opened nothing."""

    def back(what: str, name: str, kind: str, o: Opened) -> str:
        names = touched_settings(name, kind, o)
        before = read_settings(t, names)
        if unread := [k for k in names if k not in before]:
            t.note(f"{what}: no setting {', '.join(unread)} to compare")
        t.keys(f"{t.back_swipe} {SWIPE_WAIT_MS}")
        after = read_settings(t, before)
        back_landed(t, name, kind, o.shown, f"{what}, swiped back")
        for k, v in before.items():
            if k in after and after[k] != v:
                t.fail(f"{what}, swiped back: it set {k} from {v!r} to {after[k]!r}")
        return what

    return swipe_step(t, back, nothing=False)


def pull_down(t: RockboxTorture, what: str) -> str | None:
    """The pull down from the top edge (pull_swipe), music playing: None
    once it gave Now Playing; else the step's text, skipped when nothing
    plays (the pull has no Now Playing to give), or failed"""
    if t.health().num("audio") not in (AUDIO_PLAYING, AUDIO_PAUSED):
        return t.skip(f"{what}: nothing playing")
    t.keys(f"{t.pull_swipe} {SWIPE_WAIT_MS}")
    if (after := t.health().num("act")) != ACT_WPS:
        t.fail(f"{what}: the pull down left act {after} ({t.screen('pull')})")
        return what
    return None


def is_keyboard(name: str, o: Opened) -> bool:
    """O, opened by the item NAME, is the keyboard (KEYBOARD_ITEMS), where a
    pull does nothing by design"""
    return o.own_screen and bool(KEYBOARD_ITEMS.search(name))


@rockbox_scenario("pullswipe", area="ui", weight=4, needs={TOUCH_GESTURES})
def pullswipe(t: RockboxTorture) -> str | None:
    """The pull down from the top edge (pull_swipe), music playing, must
    give Now Playing from any screen a menu opens outside plugins (the
    lists and screens of their own homeswipe opens: swipe_step), with
    Screen Transitions on (Now Playing drops in) or off, at random. Left
    out: what homeswipe leaves out, and the keyboard. Skipped when nothing
    plays (no library, or a screen that stopped it)."""

    def pull(what: str, name: str, _kind: str, o: Opened) -> str:
        if is_keyboard(name, o):
            return f"{what}, left out: the keyboard, where a pull does nothing"
        return pull_down(t, what) or what

    return swipe_step(t, pull, nothing=True)


def other_selection(before: Sel, after: Sel) -> str:
    """Why the list AFTER is not BEFORE's ("": it is): the same list with
    the same item selected (a shown value may change: same_item)"""
    if (after.title, after.index) != (before.title, before.index) or \
            not same_item(after.item, before.item):
        return (f"{after.title!r} with {after.item!r} selected, not {before.title!r} "
                f"with {before.item!r}")
    return ""


def same_screen(before: Sel, after: Sel, own: bool) -> str:
    """Why the list AFTER (`sel` once a pulled Now Playing was left) is not
    the screen BEFORE the pull ("": it is): the same selection
    (other_selection), drawn again; a screen of its own (OWN) draws no
    list, so its opener's must be as it was"""
    if why := other_selection(before, after):
        return why
    if own and after.draws != before.draws:
        return "a list drawn where its screen of its own was"
    if not own and after.draws == before.draws:
        return "its list not drawn again"
    return ""


def short_pull(t: RockboxTorture) -> str:
    """pull_swipe let go short and slow: a quarter past the scroll threshold
    (2.5 mm at lcd_dpi, where a drag starts), under the three quarters of
    the edge's zone (two thresholds) that take it (swipe_taken()), in a
    second"""
    m = re.fullmatch(r"@(\d+):(\d+)>\d+:\d+", t.pull_swipe)
    assert m and t.lcd_dpi, (t.pull_swipe, t.lcd_dpi)
    x, y = int(m[1]), int(m[2])
    return f"@{x}:{y}>{x}:{y + round(t.lcd_dpi * 2.5 / 25.4 * 1.25)}+"


def pulled_short(t: RockboxTorture, what: str, o: Opened, before: Sel | None) -> str:
    """pullreturn's pull let go short (short_pull), music playing: the
    screen must stay as it was, its activity and selection; Now Playing,
    opened at once where it is drawn along the finger (transition.c
    pull_drag()), leaves as fast, and must not be taken"""
    log = t.sh("log")
    t.keys(f"{short_pull(t)} {SWIPE_WAIT_MS}")
    new = log_after(log, t.sh("log"))
    if drawn := next((ln for ln in new if "Now Playing drawn along" in ln), None):
        what += f" ({drawn.rsplit(': ', 1)[-1]})"
        if drawn.endswith("drops"):
            t.fail(f"{what}: taken ({drawn})")
    if (act := t.health().num("act")) != o.act:
        t.fail(f"{what}: act {act} after it, not {o.act} as before the pull "
               f"({t.screen('pull')})")
    elif before is not None and (after := t.selection()) is not None and \
            (why := other_selection(before, after)):
        t.fail(f"{what}: {why} ({t.screen('pull')})")
    return what


@rockbox_scenario("pullreturn", area="ui", weight=4, needs={TOUCH_GESTURES})
def pullreturn(t: RockboxTorture) -> str | None:
    """Now Playing pulled down (pull_down) over a screen a menu opens
    (swipe_step's), then left as by Back, by one of the Back key
    (wps_back_key), the back stroke or a theme switched in it, at random
    (the stroke up from the bottom is Home there too: homeswipe): the screen it was
    pulled from must be back
    as it was, its activity and its list with the same item selected,
    drawn again (a screen of its own draws itself: its opener's list stays
    as it was), as a phone's does (root_menu_now_playing_over(): builds
    without PULL_OVER_SYMBOL skip). Left out: what pullswipe leaves out, and
    Calibrate, whose raw touches give Now Playing the old way. Now Playing
    already beneath (opened from its context menu) never is: swipe_step
    starts from the main menu. The theme switch stops playback (as
    upstream), which ends Now Playing; its skin parse runs on the UI
    thread on top of the screen beneath and Now Playing over it, the main
    stack's deepest (the step's `mem` judges it, STACK_FULL_PCT); the
    step's restore() loads the run's theme again. Some steps (PULL_SHORT_P,
    with lcd_dpi known) let the pull go short instead: pulled_short."""
    if not image_has(t.image, PULL_OVER_SYMBOL):
        return t.skip(f"the build has no {PULL_OVER_SYMBOL}: Now Playing goes to the browser")

    def pull_and_leave(what: str, name: str, _kind: str, o: Opened) -> str:
        if is_keyboard(name, o):
            return f"{what}, left out: the keyboard, where a pull does nothing"
        if o.own_screen and name == CALIBRATE_ITEM:
            return f"{what}, left out: {name}, whose touches are raw"
        before = t.selection()
        if t.lcd_dpi and t.rng.random() < PULL_SHORT_P and \
                t.health().num("audio") in (AUDIO_PLAYING, AUDIO_PAUSED):
            return pulled_short(t, what + ", pulled short", o, before)
        if (end := pull_down(t, what)) is not None:
            return end
        ways = {"the Back key": t.wps_back_key, "the back stroke": t.back_swipe,
                "a theme switched in it": t.rng.choice(t.theme_cfgs)}
        way = t.rng.choice([w for w, keys in ways.items() if keys])
        what += f", Now Playing left by {way}"
        if way == "a theme switched in it":
            what += f" ({ways[way]})"
            t.sh(f"cfg {ways[way]}")
            time.sleep(4 + SWIPE_WAIT_MS / 1000)
        else:
            t.keys(f"{ways[way]} {SWIPE_WAIT_MS}")
        if (act := t.health().num("act")) != o.act:
            t.fail(f"{what}: act {act} after it, not {o.act} as before the pull "
                   f"({t.screen('pull')})")
        elif before is None or (after := t.selection()) is None:
            t.note("a build without `sel`: trusted")
        elif why := same_screen(before, after, o.own_screen):
            t.fail(f"{what}: {why} ({t.screen('pull')})")
        return what

    return swipe_step(t, pull_and_leave, nothing=True)


# ---------------------------------------------------------------- the card and USB

@rockbox_scenario("fs", area="storage", weight=4)
def fs(t: RockboxTorture) -> str:
    """Files made and counted after each (`mkcheck`), some deleted, the rest
    counted, made again: a lost or failed create is a filesystem bug"""
    n = t.rng.randint(5, 80)
    d = f"/torture{t.rng.randint(0, 3)}"
    nowrite = " nowrite" if t.rng.random() < 0.3 else ""
    what = f"{d} n={n}{nowrite}"
    h = t.health()
    out = t.sh(f"mkcheck {d} {n}{nowrite}", timeout=900)
    if failed := [ln for ln in out if "failed" in ln or "present after" in ln]:
        t.fail(failed[0])
        return what
    a, b = sorted(t.rng.sample(range(n), 2))
    t.sh(f"delfiles {d} {a} {b}", timeout=600)
    cnt = next((int(ln.split()[-1]) for ln in t.sh(f"count {d}") if ln.startswith("count ")), -1)
    # earlier runs may have left more in D: only a lower bound (with . and ..)
    if cnt < n - (b - a + 1) + 2:
        t.fail(f"deleted {a}..{b}: count {cnt}")
    t.sh(f"mkfiles {d} {n}", timeout=600)
    t.check_health(h)
    return what


@rockbox_scenario("sdodd", area="storage", weight=4)
def sdodd(t: RockboxTorture) -> str:
    """SD write and read-back through the unaligned (bounce buffer) path"""
    bufkb = t.rng.choice([4, 8, 16, 32])
    kb = bufkb * t.rng.randint(8, 64)
    odd = " odd" if t.rng.random() < 0.7 else ""
    what = f"{kb} KiB {bufkb}{odd}"
    h = t.health()
    out = " ".join(t.sh(f"sdtest {kb} {bufkb}{odd}", timeout=600))
    if "no " in out and "buffer" in out:
        return f"{what}: heap too fragmented for the pieces"
    m = re.search(r"errors (-?\d+)", out)
    if not m or m[1] != "0":
        t.fail(out[:150])
    t.check_health(h)
    return what


@rockbox_scenario("meta", area="db", weight=4)
def meta(t: RockboxTorture) -> str | None:
    """Metadata of a random library file (the database scan's parser), in
    under 3 s"""
    if not (track := t.library_track()):
        return t.skip("no music library")
    out = " ".join(t.sh(f"meta {track}", timeout=120))
    m = re.search(r"meta: (\d) in (\d+) ms", out)
    if not m:
        t.fail(out[:120])
    elif int(m[2]) > 3000:
        t.fail(f"slow: {m[2]} ms")
    return track


@rockbox_scenario("missing", area="playback", weight=2)
def missing(t: RockboxTorture) -> str:
    """A play of a file that is not there, sometimes over music: playback
    stops as at a playlist's end. It sat in "playing" at 0/0 for good, the
    track's metadata never coming (TS17, 2026-11-06)."""
    if t.rng.random() < 0.5:
        t.music()
    path = f"{t.card_dir}/missing-{t.rng.randint(0, 9999)}.mp3"
    h = t.health()
    t.sh(f"play {path}")
    time.sleep(4)
    if (s := t.playing()).audio == AUDIO_PLAYING:
        t.fail(f"still playing ({s.path} at {s.elapsed}/{s.length} ms) after a play "
               "of a missing file")
    t.check_health(h)
    return path


@rockbox_scenario("usb", area="usb", weight=2, needs={USB_CYCLE})
def usb(t: RockboxTorture) -> str:
    """A simulated unplug and replug during playback"""
    h = t.health()
    t.sh(f"play {CODECTEST}/mp3_320.mp3")
    t.usbcycle()
    t.check_health(h)
    return "usbcycle during playback"


@rockbox_scenario("usbconfig", area="usb", weight=1, needs={USB_CYCLE, "storage"})
def usbconfig(t: RockboxTorture) -> str:
    """A setting's line in config.cfg (and its .new) changed over USB mass
    storage while the build runs, as an installer resets a theme's keys,
    holds once the session ends, with no reboot (HAVE_USB_SETTINGS_RELOAD;
    without it the running build kept its own and wrote them back). The
    setting is set first, so that the player's own save comes before the
    session; it is put back after."""
    if not reloads_config(t.image):
        return t.skip("the build does not load a config.cfg changed over USB")
    if not t.reply("usbstorage", 10).ok:
        return t.skip("the shell has no usbstorage")
    name = t.rng.choice(sorted(USB_CONFIG_SETTINGS))
    was = parse_setting(t.sh(f"set {name}"), name)
    if was is None:
        return t.skip(f"the build has no setting {name!r}")
    values = USB_CONFIG_SETTINGS[name]
    old = t.rng.choice([v for v in values if v != was])
    new = t.rng.choice([v for v in values if v != old])
    t.sh(f"set {name}: {old}")
    if t.health().text("plugin") != "-":
        t.home()            # a plugin's buffers may hold fonts and skins: no reload there
    what = f"{name}: {old} -> {new}"
    try:
        with t.usb_disk() as root:
            files = edit_config(root, name, new)
    except (ArbError, OSError) as e:
        t.fail(f"{what}: the card over USB: {e}")
        return what
    if not files:
        t.fail(f"{what}: no /.rockbox/config.cfg or .new on the card (the set saved none)")
        return what
    got = parse_setting(t.sh(f"set {name}"), name)
    if got != new:
        t.fail(f"{what} in {' and '.join(files)} over USB, but {got} after the session"
               + ("" if usb_screen_seen(t.sh("log")) else
                  " (the session never reached the USB screen)"))
    if new != was:
        t.sh(f"set {name}: {was}")
    return f"{what} in {' and '.join(files)} over USB: {got} after the session"


# ---------------------------------------------------------------- Bluetooth

BtCase = Callable[[RockboxTorture], str]


def bt_scenario(case: str, weight: int, bumble: bool = False,
                needs: Iterable[str] = ()) -> Callable[[BtCase], BtCase]:
    """A bt-CASE step (RockboxTorture.bt_case around FN), needing this PC as
    the headset (and NEEDS); BUMBLE: it lends this PC's adapter to a Bumble
    peer"""
    def register(fn: BtCase) -> BtCase:
        def step(t: RockboxTorture) -> str:
            return t.bt_case(fn)
        step.__doc__ = fn.__doc__
        pc = {BT_PC, BT_BUMBLE} if bumble else {BT_PC}
        rockbox_scenario(f"bt-{case}", area="bt", weight=weight, needs=pc | set(needs))(step)
        return fn
    return register


@bt_scenario("onoff", 3)
def bt_onoff(t: RockboxTorture) -> str:
    """Settings > Bluetooth power with real keys: 2-6 toggles with random
    gaps (some cut a connect short), sometimes with playback stopped; it
    must auto-connect and stream after"""
    stopped = t.rng.random() < 0.3
    if stopped:
        t.sh("stop")                    # the playback buffer is released
    gaps = [t.rng.choice([0, 0.5, 2, 6]) for _ in range(t.rng.choice([2, 2, 4, 6]))]
    what = f"onoff x{len(gaps)} gaps {gaps}" + (" stopped" if stopped else "")
    for i, gap in enumerate(gaps):      # off, on, ...: ends on
        if not t.bt_toggle():
            return what
        off = i % 2 == 0
        s, secs = t.bt_wait(lambda st, off=off: (st.status == BT_OFF) == off, 10)
        if secs is None:
            t.fail(f"{what}: toggle {i + 1}: status {s.status}")
            return what
        if off:
            t.bt_settled(what, settle=False)        # built-in output, setting off
        time.sleep(gap)
    s, secs = t.bt_wait(t.bt_up, BT_CONNECT_S)
    if secs is None:
        t.bt_fail_log(what)
        t.fail(f"{what}: no auto-connect within {BT_CONNECT_S} s: status {s.status}")
        return what
    t.bt_streaming(what)
    return f"{what}, up in {secs:.1f} s"


@bt_scenario("pcdisc", 2)
def bt_pcdisc(t: RockboxTorture) -> str:
    """This PC drops the link mid-stream; the player or the PC reconnects"""
    by_pc = t.rng.random() < 0.5
    what = f"pcdisc, {'the PC' if by_pc else 'the player'} reconnects"
    t.link().disconnect()
    if t.bt_gone(what):
        time.sleep(t.rng.uniform(0, 4))
        secs = t.bt_reconnect(what, by_pc)
        if secs is not None:
            t.bt_streaming(what)
            what += f" in {secs:.1f} s"
    return what


@bt_scenario("pcpower", 0)
def bt_pcpower(t: RockboxTorture) -> str:
    """This PC's adapter off and on mid-stream or mid-connect (off by default:
    the adapter once wedged in PowerState on-disabling until bluetoothd
    restarted; skipped while other devices use the adapter)"""
    pc = t.link()
    if others := pc.others():
        return t.skip(f"pcpower: {len(others)} other device(s) on the adapter")
    mid = t.rng.random() < 0.3
    off_s = t.rng.choice([0.5, 3, 10, 25])
    what = f"pcpower{' mid-connect' if mid else ''}, off {off_s} s"
    if mid:
        t.sh("bt stack disconnect")
        t.bt_gone(what)
        t.sh(f"bt stack connect {pc.adapter}")
        time.sleep(t.rng.uniform(0.2, 3))
    off, gone = pc.power(False), False
    try:
        gone = off and t.bt_gone(what, BT_GONE_S)
        if gone:
            time.sleep(off_s)
    finally:
        on = pc.power(True)
    if not (off and on):
        return t.pc_stuck(what)
    if not gone:
        return what
    time.sleep(2)
    secs = t.bt_reconnect(what)
    if secs is not None:
        t.bt_streaming(what)
        what += f", back in {secs:.1f} s"
    return what


@bt_scenario("avrcp", 2)
def bt_avrcp(t: RockboxTorture) -> str:
    """15-40 random AVRCP commands from this PC (play, pause, skips, volume,
    stop, seeks), then Play: still linked, streaming"""
    pc = t.link()
    cmds = t.rng.choices(AVRCP, AVRCP_WEIGHTS, k=t.rng.randint(15, 40))
    what = f"avrcp x{len(cmds)}: {' '.join(cmds[:10])} ..."
    for c in cmds:
        pc.avrcp(c)
        time.sleep(t.rng.uniform(0.05, 1.0))
    pc.avrcp("Play")
    time.sleep(2)
    s = t.bt_status()
    if not t.bt_up(s):
        t.fail(f"{what}: link lost: status {s.status}")
    else:
        t.bt_streaming(what)
    return what


@bt_scenario("churn", 2)
def bt_churn(t: RockboxTorture) -> str:
    """A reconnect while tracks, codecs and stops change under it"""
    files = t.codec_files()
    t.sh("bt stack disconnect")
    if not t.bt_gone("churn"):
        return "churn"
    t.sh(f"bt stack connect {t.link().adapter}")
    acts: list[str] = []
    end = time.monotonic() + t.rng.uniform(4, 12)
    while time.monotonic() < end:
        r = t.rng.random()
        if 0.5 <= r < 0.85 and t.health().num("audio") not in (AUDIO_PLAYING, AUDIO_PAUSED):
            # Now Playing's keys with nothing playing: `wps` shows no Now
            # Playing, and they would work the file browser instead (TS17
            # torture 2026-12-11 step 623: Right held opened a video there)
            r = 0.0 if files else 1.0
        if r < 0.5 and files:
            acts.append(t.rng.choice(files))
            t.sh(f"play {CODECTEST}/{acts[-1]}")
        elif r < 0.85:
            acts.append(t.rng.choice(["R", "L", "S", "R+"]))
            t.sh("wps")
            t.keys(acts[-1], playing=True)
        else:
            acts.append("stop")
            t.sh("stop")
        time.sleep(t.rng.uniform(0.2, 1.5))
    what = "churn: " + " ".join(acts)
    s, secs = t.bt_wait(t.bt_up, BT_CONNECT_S)
    if secs is None:
        t.fail(f"{what}: no connection within {BT_CONNECT_S} s: status {s.status}")
        return what
    if track := t.library_track():        # test files are short
        t.sh(f"play {track}")
        time.sleep(2)
    t.bt_streaming(what)
    return what


@bt_scenario("rate", 2)
def bt_rate(t: RockboxTorture) -> str:
    """The output moves to the headset with tracks at the other rate loaded
    and still buffering: they must play on (a PCM ring sized by the rate was
    remade under them, and every later play sat at 0/0: TS17 torture 12).
    The link drops, a queue at the rate the stream does not use plays on the
    built-in output, the link comes back; it drops again and a file at the
    stream's rate plays."""
    full = " ".join(t.sh("status full"))
    stream_hz = 48000 if (m := re.search(r" freq (\d+)", full)) and m[1] == "48000" else 44100
    other_hz = 44100 if stream_hz == 48000 else 48000
    files = t.stress_files()
    other = [f for f in files if STRESS_RATES[other_hz].search(f)]
    same = [f for f in files if STRESS_RATES[stream_hz].search(f)]
    if not other or not same:
        t.fail(f"rate: no {other_hz} and {stream_hz} Hz files in {STRESS}")
        return "rate"
    t.rng.shuffle(other)
    queue = other[0]
    for f in other[1:]:                 # as many as the shell's line takes
        if len(f"play {queue};{f}") <= SHELL_LINE:
            queue += f";{f}"
    what = f"rate: {queue.count(';') + 1} at {other_hz} Hz, the stream at {stream_hz}"
    t.sh("bt stack disconnect")
    if not t.bt_gone(what):
        return what
    t.sh(f"play {queue}")
    time.sleep(t.rng.uniform(1, 4))
    if t.bt_reconnect(what) is None:
        return what
    time.sleep(2)
    if (audio := t.health().num("audio")) != AUDIO_PLAYING:
        t.fail(f"{what}: audio {audio} after the output moved to the headset")
        return what
    if not t.bt_streaming(what):
        return what
    t.sh("bt stack disconnect")
    if not t.bt_gone(what):
        return what
    f = t.rng.choice(same)
    t.sh(f"play {f}")
    t.expect_playing(f, f"play {f}")
    if t.bt_reconnect(what) is not None:
        t.bt_streaming(what)
    return f"{what}, then {PurePosixPath(f).name}"


@bt_scenario("disturb", 2)
def bt_disturb(t: RockboxTorture) -> str:
    """A theme switch, a USB cycle, a plugin, browsing, an inquiry or LCD
    sleep while streaming: still linked, streaming"""
    disturbance = t.rng.choice(["theme", "plugin", "browse", "scan", "sleep"]
                               + (["usb"] if USB_CYCLE in t.features else []))
    what = f"disturb: {disturbance}"
    if disturbance == "theme":          # stops playback, as upstream
        cfg = t.rng.choice(t.theme_cfgs)
        t.sh(f"cfg {cfg}")
        time.sleep(4)
        what += f" {cfg}"
    elif disturbance == "usb":
        t.usbcycle()
    elif disturbance == "plugin":
        what += f" {plugins(t)}"
    elif disturbance == "browse":
        t.keys("L L L L D S 1000 D S 1000 S 2000 L L L L")
    elif disturbance == "scan":         # an inquiry while streaming
        t.sh("bt stack scan")
        time.sleep(12)
        found = [ln for ln in t.sh("bt stack list") if ln.startswith("bt found")]
        what += f", {len(found)} found"
    else:
        t.sh(f"cfg {t.card_path('t_sleep.cfg')}")
        time.sleep(9)
        t.keys("D 1500")
        t.sh(f"cfg {t.card_path('t_wake.cfg')}")
    s, secs = t.bt_wait(t.bt_up, BT_CONNECT_S)     # the plugin may have needed a boot
    if secs is None:
        t.fail(f"{what}: link lost: status {s.status}")
    else:
        t.bt_streaming(what)
    return what


@bt_scenario("reboot", 1)
def bt_reboot(t: RockboxTorture) -> str:
    """A boot while streaming: it must auto-connect at boot"""
    what = "reboot while streaming"
    t.boot()
    s, secs = t.bt_wait(t.bt_up, BT_CONNECT_S)
    if secs is None:
        t.bt_fail_log(what)
        t.fail(f"{what}: no auto-connect after the boot: status {s.status}")
        return what
    t.bt_streaming(what)
    return what


# A game that reads buttons, passes no system event on and takes no heap
BUSY_GAME = f"{ROCKS}/games/robotfindskitten.rock"


@bt_scenario("busy", 2)
def bt_busy(t: RockboxTorture) -> str:
    """The headset comes or goes while a screen that drops system events is
    open, the stack's audio event among them: the recording screen (TS28
    long1 456: playback stayed on the built-in output with the stream
    ready) or a game. The stack posts it again until the routing takes
    it, so the output follows within seconds of leaving the screen, a
    headset that went pauses playback, and it streams after."""
    comes, game = t.rng.random() < 0.5, t.rng.random() < 0.5
    screen = "a game" if game else "the recording screen"
    want = SINK_BT if comes else SINK_BUILTIN
    what = f"busy: the headset {'comes' if comes else 'goes'} in {screen}"
    if comes:
        t.sh("bt stack disconnect")
        if not t.bt_gone(what):
            return what
    if game:
        t.run_plugin(BUSY_GAME)
        if not t.wait_in_plugin():
            t.fail(f"{what}: {BUSY_GAME} did not start")
            return what
        t.bt_ignore.add("ui_late")      # the shell's UI ping is dropped too
    elif (act := t.menu("recording")) != ACT_RECORDING:
        if t.heap_refused():
            return t.skip("busy: the recording screen refused: not enough memory")
        t.menu_fail(f"main menu -> Recording gave activity {act}")
        return what
    if comes:
        connected = t.bt_reconnect(what) is not None
    else:
        t.sh("bt stack disconnect")
        t.bt_lost += 1                  # playing on in a game: stalled till the route follows
        s, secs = t.bt_wait(lambda st: st.status < BT_CONNECTED, 10)
        if connected := secs is None:
            t.fail(f"{what}: still connected after 10 s: status {s.status}")
    if connected == comes:
        time.sleep(2 * BT_SETTLE_S)     # the stream opens or goes: its event dropped
    held = t.bt_status().sink
    if not (t.close_plugin() if game else t.home()):
        t.fail(f"{what}: could not leave {screen}")
        return what
    if connected != comes:
        return what
    s, secs = t.bt_wait(lambda st: st.sink == want, BT_SETTLE_S)
    if secs is None:
        t.fail(f"{what}: the output still on sink {s.sink} {BT_SETTLE_S} s after the screen")
        return what
    what += f": sink {held} in it, {want} {secs:.0f} s after"
    if not comes:
        if t.health().num("audio") == AUDIO_PLAYING:
            t.fail(f"{what}: still playing after the headset went away")
        if t.bt_reconnect(what) is None:
            return what
    t.bt_streaming(what)
    return what


@bt_scenario("forget", 1)
def bt_forget(t: RockboxTorture) -> str:
    """The player forgets this PC mid-stream, the PC forgets the player, and
    the player pairs with it again (a bluetoothctl agent answers BlueZ's
    prompts): paired, streaming. BlueZ turns down a Just Works pairing from
    a device it still holds a key for (main.conf JustWorksRepairing, default
    never; TS17 torture 8 step 40), so its key goes too, as a user's would."""
    pc = t.link()
    what = "forget the PC, pair again"
    secs = None
    t.sh(f"bt stack forget {pc.adapter}")
    if t.bt_gone(what):
        pc.remove()
        with t.pairing(True):
            secs = t.bt_reconnect(what)
    if not t.bt_paired():
        t.fail(f"{what}: this PC is not among the player's paired devices again")
    if secs is not None:
        t.bt_streaming(what)
        what += f" in {secs:.1f} s"
    return what


@bt_scenario("capture", 2)
def bt_capture(t: RockboxTorture) -> str:
    """The stream as this PC hears it: CAPTURE_S s of the tone's loud part
    recorded from the null sink, both tones, no dropouts"""
    pc = t.link()
    tone = t.tone
    t.sh(f"play {tone}")
    what = f"capture {tone}"
    s, secs = t.bt_wait(lambda st: st.status == BT_STREAMING, 10)
    if secs is None:
        t.fail(f"{what}: not streaming: status {s.status} sink {s.sink}")
        return what
    lo, hi = CAPTURE_FROM_MS
    end = time.monotonic() + 10
    while (((p := t.playing()).path != tone or p.elapsed < lo)
           and time.monotonic() < end):
        time.sleep(0.2)
    if p.path != tone or not lo <= p.elapsed <= hi:
        t.fail(f"{what}: playing {p.path} at {p.elapsed} ms, not the tone at {lo}..{hi} ms")
        return what
    wav = t.step_file("bt-capture", ".wav")
    pcsink.record(wav, pc.sink, t.rng.randint(*CAPTURE_S))
    lines: list[str] = []
    r = analysis.analyse_wav(wav, lines.append)
    t.transcript += ["", f"{wav.name}, from {p.elapsed} ms into the tone:", *lines]
    what += f", {r.seconds:.1f} s from {p.elapsed} ms"
    if bad := capture_problems(r):
        t.fail(f"{what}: " + "; ".join(bad))
    return what


def capture_problems(r: analysis.WavAnalysis) -> list[str]:
    """What is wrong with a capture of the tone's loud part"""
    bad = [f"channel {ch}: tone {hz and round(hz)} Hz, want {want:g}"
           for ch, (hz, want) in enumerate(zip(r.medians, TONE_HZ, strict=False))
           if hz is None or abs(hz - want) > want * TONE_HZ_TOL]
    if r.seconds < min(CAPTURE_S) - 1:
        bad.append(f"only {r.seconds:.1f} s recorded")
    gaps = [(round(s, 2), round(ms)) for s, ms in r.gaps if ms >= CAPTURE_GAP_MS]
    if gaps:
        bad.append(f"{len(gaps)} dropouts (s, ms): {gaps[:5]}")
    return bad


def peer_failure(log: Path) -> str:
    """A failed Bumble peer's last words"""
    try:
        lines = [ln for ln in log.read_text(errors="replace").splitlines() if ln.strip()]
    except OSError:
        return "no peer log"
    return " | ".join(lines[-4:])[:300]


@bt_scenario("headset", 2, bumble=True)
def bt_headset(t: RockboxTorture) -> str:
    """This PC's adapter as a headset (`arb bt-peer pcheadset`) that pages
    the player 3-8 times: role switches, links that vanish once the music
    plays, re-pages that vanish again. Every cycle must reach the music;
    then the player pairs with this PC again and streams. If this PC's
    adapter stops (Bumble lost its USB transport), the cycles end there
    and the adapter gets a USB reset before BlueZ takes it back."""
    pc = t.link()
    if others := pc.others():
        return t.skip(f"headset: {len(others)} other device(s) on the adapter")
    cycles, seed = t.rng.randint(3, 8), t.rng.randrange(1 << 30)
    out = t.step_file("headset", "")
    what = f"headset x{cycles} seed {seed} ({out.name})"
    if (note := t.lend_adapter(what)) is not None:
        return note
    from ..btpeer import pcheadset  # noqa: PLC0415 (Bumble)
    opts = HeadsetOptions(out=out, adapter=pc.transport, player=pc.player, cycles=cycles,
                          switch_after=(0.0, 6.0), switch_share=0.8, lose_share=0.4,
                          relose_share=0.4, repage_wait=40.0, seed=seed)
    limit = cycles * HEADSET_CYCLE_S + HEADSET_SPARE_S
    t.sh("bt stack sink bt")
    if track := t.library_track():
        t.sh(f"play {track}")
    try:
        with t.mirror():
            pcheadset.main(opts, limit=limit, echo=False)
    except TimeoutError:
        t.fail(f"{what}: the cycles still ran after {limit} s")
    finally:
        try:
            lines = (out / "cycles.txt").read_text().splitlines()
        except OSError:
            lines = []
        stopped = [ln for ln in lines if pcheadset.ADAPTER_LOST in ln]
        t.take_back_adapter(what, usb_reset=bool(stopped))
    bad = [ln.split(" ", 2)[2] for ln in lines
           if not re.search(r"cycle \d+: ok;", ln) and ln not in stopped]
    lost = t.bt_lost = sum("vanished" in ln for ln in lines)
    what += f": {len(lines) - len(bad) - len(stopped)} of {cycles} ok, {lost} lost"
    if stopped:
        # this PC's controller, not the player (it kept the dead link,
        # as it would a headset's that stopped acknowledging)
        what += f"; {stopped[0].split(' ', 2)[2].split(';')[0]}, the cycles end there"
    if bad or (len(lines) < cycles and not stopped):
        t.fail(f"{what}: " + ("; ".join(bad[:3]) or f"{len(lines)} cycles ran"))
    return what


@bt_scenario("hid", 2, bumble=True, needs={BT_HID})
def bt_hid(t: RockboxTorture) -> str:
    """This PC's adapter as a DualShock 4 or keyboard (`arb yp3 bt-peer
    hid`) that the player scans for and pairs with, then 4-10 random keys
    (never A), sometimes with music and 30 s more connected: the player
    must see each key. Then it pairs with this PC again and streams."""
    pc = t.link()
    if others := pc.others():
        return t.skip(f"hid: {len(others)} other device(s) on the adapter")
    kind = t.rng.choice(["ds4", "keyboard"])
    press = t.rng.choices(HID_KEYS + (HID_DS4_KEYS if kind == "ds4" else []),
                          k=t.rng.randint(4, 10))
    play = t.library_track() if t.rng.random() < 0.4 else None
    out = t.step_file("hid", "")
    what = f"hid {kind} {' '.join(press)!r}{' playing' if play else ''} ({out.name})"
    if (note := t.lend_adapter(what)) is not None:
        return note
    from ..btpeer import hid  # noqa: PLC0415 (Bumble)
    opts = HidOptions(out=out, kind=kind, press=press, just_works=kind == "keyboard",
                      forget=True, play=play, stay=30.0 if play else 0.0)
    try:
        if hid.main_air(opts, t.shell, pc.transport, pc.player, limit=HID_LIMIT_S, echo=False):
            t.fail(f"{what}: {peer_failure(out / 'peer.log')}")
    except TimeoutError:
        t.fail(f"{what}: still running after {HID_LIMIT_S} s")
    finally:
        t.keys("UL 500")                # Home: the keys may have left a menu open
        t.take_back_adapter(what)
    return what


# ---------------------------------------------------------------- commands

@command("crawl-coverage", help="the torture crawl's graph of the UI: coverage, or Graphviz dot",
         needs={"shell"},
         args=[arg("--graph", action="store_true", help="the graph as Graphviz dot")])
def crawl_coverage(ctx: Context, args: Namespace) -> int:
    """From [targets.NAME] menu_coverage (default <paths.build>/menu-coverage-NAME.json)"""
    cov = Coverage(coverage_file(ctx.t))
    print("\n".join(cov.dot() if args.graph else cov.summary()))
    return 0
