"""A card bigger than the player's RAM was sized for: `arb media-scale`'s set
(scale.py; /scale/library, ~9,500 tagged tracks in ~1,000 folders, and
/scale/folders, folders of 255 to 2000 entries) in the card kit. Weight 0:
a test pass or `--only` runs them; a database rebuild of that card takes
minutes.

    arb yp3 test build/x/rockbox.elf build/test/RUN --only scale,scalestop,rfascale,bigdir
"""

from __future__ import annotations

import re
import time

from .rockbox_torture import (
    ACT_DATABASE,
    AUDIO_PLAYING,
    NO_DATABASE,
    ROCKS,
    RockboxTorture,
    ls_entries,
    rockbox_scenario,
)

SCALE = "/scale"                    # scale.py's set on the card
SCALE_LIBRARY = f"{SCALE}/library"
SCALE_FOLDERS = f"{SCALE}/folders"
SCALE_BUILD_S = 2400                # a database rebuild of the set, at most
# An update over a capped database looks up each track it doesn't hold in
# the filename tag file, a whole pass each: ~2.6 tracks/s on the S (12/17,
# 1,932 held of 9,577), so the 9,500 set takes over an hour; 20,077 tracks
# took 13,998 s (12/18)
SCALE_UPDATE_S = 6 * 3600
SCALE_SCAN_S = 1200                 # Random Folder Advance's folder scan, at most
RFA = f"{ROCKS}/apps/random_folder_advance_config.rock"

DB_FULL = re.compile(r"Database full: (\d+) of (\d+) tracks")     # LANG_DATABASE_FULL
DB_STATUS = re.compile(r"db init (\d) ready (\d) delayed (\d)")
DB_DONE = re.compile(r"db commit: done, (\d+) entries")            # a dev build's log
DB_FAILED = re.compile(r"db commit: failed at tag")
DB_TEMP = "database_tmp.tcd"        # the scan's entries until a commit takes them
DIR_FULL = "Dir Buffer is Full!"    # LANG_SHOWDIR_BUFFER_FULL
# How the plugin's scan ends (RFA_CHECKED builds), and Edit on a list too
# big for the plugin buffer
RFA_SCAN_END = re.compile(r"^(Done: (\d+) folders|Scan stopped: (\d+) folders|"
                          r"(\d+) folders, \d+ not scanned|Could not write the folder list)")
RFA_TOO_MANY = re.compile(r"^Too many folders: \d+ \(room for \d+\)")


def scale_card(t: RockboxTorture, what: str) -> bool:
    """WHAT of the set on the card; the step skipped (False) without it"""
    parent, name = what.rsplit("/", 1)
    if f"{name}/" in ls_entries(t.sh(f"ls {parent}")):
        return True
    t.skip(f"no {what} on the card (arb media-scale, card kit)")
    return False


def db_build(t: RockboxTorture, cmd: str, limit: float,
             stop_after: float | None = None) -> str | None:
    """CMD ("db rebuild", "db update") to its end (with STOP_AFTER, Left
    pressed that many seconds in, as a user stops it), the database clean
    after it: no failed tag, ready, no commit left for the next boot (its
    temp file, the delayed flag); what it did, or None: it never ended (or
    had ended before Left)"""
    t.sh("log")                         # only this build's lines below
    seen = len(t.msgs())
    t0 = time.monotonic()
    t.sh(cmd)
    time.sleep(10)
    if stop_after is not None:
        time.sleep(max(0.0, stop_after - 10))
        if not t.health().num("db"):
            t.fail(f"{cmd}: over before Left, {stop_after:.0f} s in (nothing to stop)")
            return None
        t.keys("L")
        t0 = time.monotonic()           # from here: how long the stop takes
    while t.health().num("db") and time.monotonic() - t0 < limit:
        time.sleep(5 if stop_after is not None else 15)
    secs = time.monotonic() - t0
    name = cmd.removeprefix("db ") + (" stopped by Left" if stop_after is not None else "")
    if t.health().num("db"):
        t.fail(f"{name}: still running after {secs:.0f} s")
        return None
    time.sleep(5)                       # the "Database full" splash, after the build
    log = t.sh("log")
    full = next((m for _, text in t.msgs()[seen:] if (m := DB_FULL.search(text))), None)
    done = next((m for ln in log if (m := DB_DONE.search(ln))), None)
    what = (f"database full: {full[1]} of {full[2]} tracks" if full
            else f"{done[1]} entries" if done else "nothing to commit")
    what = f"{name}: {what} in {secs:.0f} s"
    if failed := next((ln for ln in log if DB_FAILED.search(ln)), None):
        t.fail(f"{what}: the commit failed ({failed})")
    st = next((m for ln in t.sh("db") if (m := DB_STATUS.search(ln))), None)
    if st is None or st[2] != "1" or st[3] != "0":
        t.fail(f"{what}: database not ready, or its commit left for the next "
               f"boot ({st[0] if st else 'no db status'})")
    if DB_TEMP in ls_entries(t.sh("ls /.rockbox")):
        t.fail(f"{what}: /.rockbox/{DB_TEMP} left: the next boot commits again")
    return what


def db_opens(t: RockboxTorture, what: str) -> None:
    """The Database menu opens, and a list in it"""
    act = t.menu("database")
    if act != ACT_DATABASE:
        t.fail(f"{what}: main menu -> Database gave activity {act}")
    else:
        t.keys("S 2500 S 2500")         # into a list (a tag's first entries)
    t.home()


@rockbox_scenario("scale", area="db", weight=0)
def scale(t: RockboxTorture) -> str | None:
    """A library past what the player sorts in RAM: a rebuild, then an
    update over it, each end with the database clean (no temp file, no
    commit left for the next boot) holding every track or saying "Database
    full: N of M tracks", and the Database menu opens. (A commit that ran
    out of RAM used to leave the database dirty, retried at every boot,
    and wrote past its buffer.)"""
    if "database" not in t.main_menu:
        return t.skip(NO_DATABASE)
    if not scale_card(t, SCALE_LIBRARY):
        return None
    t.sh("stop")
    h = t.health()
    built = db_build(t, "db rebuild", SCALE_BUILD_S)
    if built is None:
        return None
    updated = db_build(t, "db update", SCALE_UPDATE_S)
    if updated is None:
        return built
    what = f"{built}; {updated}"
    db_opens(t, what)
    t.check_health(h)
    return what


@rockbox_scenario("scalestop", area="db", weight=0)
def scalestop(t: RockboxTorture) -> str | None:
    """Left a minute into an update over a database the RAM's limit has
    filled (scale's rebuild first): the update stops, the database is clean
    and the Database menu opens. (That update takes over an hour; Left is
    the user's way out.)"""
    if "database" not in t.main_menu:
        return t.skip(NO_DATABASE)
    if not scale_card(t, SCALE_LIBRARY):
        return None
    st = next((m for ln in t.sh("db") if (m := DB_STATUS.search(ln))), None)
    if st is None or st[2] != "1":
        return t.skip("no database on the card (run scale first)")
    t.sh("stop")
    h = t.health()
    what = db_build(t, "db update", 600, stop_after=60)
    if what is None:
        return None
    db_opens(t, what)
    t.check_health(h)
    return what


@rockbox_scenario("rfascale", area="plugins", weight=0)
def rfascale(t: RockboxTorture) -> str | None:
    """Random Folder Advance on the big set: Scan Folders ends with its
    message; Edit opens the list or says it is too big; Play Shuffled
    plays. (Edit, Export and Play Shuffled read past the plugin buffer on
    a list bigger than it.)"""
    if not scale_card(t, SCALE_LIBRARY):
        return None
    if "random_folder_advance_config.rock" not in ls_entries(t.sh(f"ls {ROCKS}/apps")):
        return t.skip(f"no {RFA}")
    t.sh("stop")
    h = t.health()
    t.run_plugin(RFA)
    time.sleep(3)
    t.keys("D 300 S")                   # the menu: Play Shuffled, Scan Folders, Edit, ...
    t0 = time.monotonic()
    end = None
    while end is None and time.monotonic() - t0 < SCALE_SCAN_S:
        time.sleep(10)
        end = next((m for _, text in t.msgs() if (m := RFA_SCAN_END.match(text))), None)
    secs = time.monotonic() - t0
    if end is None:
        t.fail(f"Scan Folders: no end message after {secs:.0f} s")
        t.home()
        return None
    what = f"scan: {end[0]} ({secs:.0f} s)"
    if end[0].startswith("Could not write"):
        t.fail(what)
    t.keys("2500 D 300 S 3000")         # Edit
    if any(RFA_TOO_MANY.match(text) for _, text in t.msgs()):
        what += "; Edit: too many folders"
    else:
        what += "; Edit opened"
        t.keys("L 1500")                # out of Edit, unchanged: no "Save Changes?"
    # Play Shuffled: the playlist fills first (to its limit on a big card:
    # "Playlist Buffer Full", the S 12/17 started 7 s after the press)
    t.keys("1500 U 300 U 300 S 4000")
    t0 = time.monotonic()
    s = t.playing()
    while s.audio != AUDIO_PLAYING and time.monotonic() - t0 < 30:
        time.sleep(2)
        s = t.playing()
    if s.audio != AUDIO_PLAYING:
        t.fail(f"{what}; Play Shuffled: audio {s.audio}")
    else:
        what += f"; plays {s.path}"
    t.sh("stop")
    t.home()
    t.check_health(h)
    return what


@rockbox_scenario("bigdir", area="ui", weight=0)
def bigdir(t: RockboxTorture) -> str | None:
    """Folders of 255 to 2000 entries in Files: those within "Max files in
    dir" open without a message, a bigger one opens with "Dir Buffer is
    Full!", and the UI answers after each"""
    if not scale_card(t, SCALE_FOLDERS):
        return None
    folders = sorted(int(n.rstrip("/")) for n in ls_entries(t.sh(f"ls {SCALE_FOLDERS}"))
                     if n.rstrip("/").isdigit())
    if not folders:
        return t.skip(f"no numbered folders in {SCALE_FOLDERS}")
    t.rng.shuffle(folders)
    h = t.health()
    seen: list[str] = []
    full_at: list[int] = []
    for n in folders:
        t.msgs()
        before = len(t.pending)
        # the folder opens with its first entry selected (scale.py's names)
        t.sh(f"browse {SCALE_FOLDERS}/{n:04d}/0001 entry.mp3")
        time.sleep(4)
        full = any(text == DIR_FULL for _, text in t.msgs()[before:])
        if full:
            full_at.append(n)
        if t.health().num("ui_age") > 10:
            t.fail(f"{n} entries: the UI did not answer")
        seen.append(f"{n}{' full' if full else ''}")
    # the limit is a setting: below it no message, above it the message
    if full_at and any(n > min(full_at) for n in folders if n not in full_at):
        t.fail(f"'{DIR_FULL}' not monotonic in the size: {', '.join(seen)}")
    if min(folders) <= 255 and min(folders) in full_at:
        t.fail(f"{min(folders)} entries: '{DIR_FULL}' under every limit")
    t.home()
    t.check_health(h)
    return ", ".join(seen)
