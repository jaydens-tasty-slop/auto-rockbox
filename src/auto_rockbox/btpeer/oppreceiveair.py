"""bt-peer oppreceive on a player (`arb yp3 bt-peer oppreceive`): the player
sends files to this PC as its file browser's "Send via Bluetooth" does once
a device is picked, started on its dev shell (`bt stack send ADDR PATH`:
the apps' own send, its screens and Cancel key), and this PC takes them
through BlueZ (pcreceive.py's receiver: no obexd, no Bumble; the adapter
stays BlueZ's, paired with the player).

The files are made here (the same bytes each run: random, or with pattern
a counter) and copied to the card's /arb-oppreceive over USB mass storage;
then the dev build boots with its shell and the cases run in turn on that
one boot:

    one      a file (size), taken: it must arrive whole
    big      a 5 MiB file (big), taken: whole; its KiB/s is the throughput
    folder   a folder of three files, two of them in its folders (one and
             two levels down) beside an empty one: each whole (they come
             side by side: object push carries names, not folders)
    decline  the one file, refused at its offer: the player says declined
    refuse   the big file, refused once `at` bytes of it came: failed
    cancel   the big file, cancelled on the player (Left, its Cancel key,
             through the shell) once `at` bytes of it came here: an Abort,
             and cancelled

Each case is judged on the player's push result (`bt stack push` once its
send is over: the result, and for a whole case the files sent), on what
reached this PC against the files on the card (each once, its Length and
SHA-256 the same; nothing else, nothing whole that should not be), on the
device that connected (the player), on the folder headers each file came
with (sent_folders()) and on the requests (each with the ConnectionID).

Exit 0: PASS. Outputs in OUT: peer.log, bluez.log, files/ (what went on the
card), received/, cases.txt.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

from ..shell import Reply
from .logs import log, peer_logging, why
from .obex import damage, make_file, sent_folders
from .options import OPP_AIR_CASES, OppReceiveAirOptions
from .pcreceive import Link, Policy, Receiver, file_line

CARD_DIR = "arb-oppreceive"     # the files' folder on the card
FOLDER = "folder"               # ...and the folder case's, in it
FOLDER_FILES = (("a.bin", 100), ("sub/b.bin", 64 << 10), ("sub/deeper/c.bin", 200 << 10))
FOLDER_EMPTY = "empty"          # a folder in it with no files, passed over
CANCEL_KEY = "L"                # dev shell key script: Left, Cancel on the progress screen
POLL_S = 0.5                    # the player's push status, while it sends
WATCH_S = 0.05                  # the bytes in here, for a cancel
SEND_S = 60.0                   # a send's own time: link, offers, result splash
SLOWEST = 20 << 10              # bytes/s the deadline allows for
PUSH_LINE = re.compile(r"bt push (\w+) (\w+) (\d+) (\d+)/(\d+)( sending)?")
OUTCOME = {"declined": "refused", "failed": "refused", "cancelled": "aborted"}

ShellCall = Callable[[str, float], Reply]   # a dev shell command line, its timeout
CardMount = Callable[[], AbstractContextManager[Path]]
Booted = Callable[[], AbstractContextManager[None]]


@dataclass
class Source:
    """A file the player sends: here, and its path in CARD_DIR"""

    local: Path
    rel: str
    size: int
    sha256: str

    @property
    def name(self) -> str:
        return Path(self.rel).name


@dataclass
class Case:
    name: str
    path: str                       # what the player sends, on the card
    sources: list[Source]
    want: str                       # the player's result: ok, declined, failed, cancelled
    policy: Policy = field(default_factory=Policy)
    cancel_at: int | None = None    # Cancel pressed once this many bytes came here


@dataclass
class PushStatus:
    """A `bt stack push` line"""

    state: str
    result: str
    files: int
    done: int
    size: int
    sending: bool


@dataclass
class Outcome:
    case: Case
    reasons: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    status: PushStatus | None = None
    kbps: float = 0.0               # whole files' throughput


def parse_status(text: str) -> PushStatus | None:
    """The last `bt push` line in TEXT"""
    found = PUSH_LINE.findall(text)
    if not found:
        return None
    state, result, files, done, size, sending = found[-1]
    return PushStatus(state, result, int(files), int(done), int(size), bool(sending))


def plan(opts: OppReceiveAirOptions) -> tuple[list[Source], list[Case]]:
    """The files (made in OUT/files) and the cases asked for, in order"""
    files = opts.out / "files"
    files.mkdir(parents=True, exist_ok=True)

    def source(rel: str, size: int) -> Source:
        path = make_file(files, size, opts.pattern)
        return Source(path, rel, size, hashlib.sha256(path.read_bytes()).hexdigest())
    one, big = source("one.bin", opts.size), source("big.bin", opts.big)
    folder = [source(f"{FOLDER}/{rel}", n) for rel, n in FOLDER_FILES]

    def card(rel: str) -> str:
        return f"/{CARD_DIR}/{rel}"
    cases = {
        "one": Case("one", card(one.rel), [one], "ok"),
        "big": Case("big", card(big.rel), [big], "ok"),
        "folder": Case("folder", card(FOLDER), folder, "ok"),
        "decline": Case("decline", card(one.rel), [one], "declined", Policy("no")),
        "refuse": Case("refuse", card(big.rel), [big], "failed", Policy(refuse_at=opts.at)),
        "cancel": Case("cancel", card(big.rel), [big], "cancelled", cancel_at=opts.at),
    }
    return [one, big, *folder], [cases[c] for c in opts.cases or OPP_AIR_CASES]


def stage(mp: Path, sources: list[Source]) -> None:
    """SOURCES into the card (mounted at MP) in CARD_DIR, nothing else there
    but the folder case's empty folder"""
    root = mp / CARD_DIR
    if root.is_dir():
        shutil.rmtree(root)
    (root / FOLDER / FOLDER_EMPTY).mkdir(parents=True)
    for s in sources:
        dest = root / s.rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(s.local, dest)


async def call(shell: ShellCall, line: str, timeout: float) -> Reply:
    return await asyncio.to_thread(shell, line, timeout)


async def run_case(opts: OppReceiveAirOptions, rx: Receiver, shell: ShellCall, to: str,
                   case: Case) -> Outcome:
    """The player sends CASE's path to TO; its status polled until the send
    is over, Cancel pressed on the way if the case says so"""
    log.info("case %s: the player sends %s (this PC answers %s%s%s)", case.name, case.path,
             case.policy.answer,
             "" if case.policy.refuse_at is None else f", refuses at {case.policy.refuse_at}",
             "" if case.cancel_at is None else f"; Cancel at {case.cancel_at}")
    rx.policy = case.policy
    first = len(rx.links)
    reply = await call(shell, f"bt stack send {to} {case.path}", 30.0)
    if not reply.ok:
        return Outcome(case, [f"bt stack send: {reply.text or 'no reply'}"])
    allowed = SEND_S + sum(s.size for s in case.sources) / SLOWEST
    deadline = time.monotonic() + allowed
    status: PushStatus | None = None
    pressed: int | None = None
    failure = None
    poll = 0.0
    while True:
        now = time.monotonic()
        if (case.cancel_at is not None and pressed is None
                and rx.file_bytes(first) >= case.cancel_at):
            pressed = rx.file_bytes(first)
            log.info("case %s: %d bytes in: Cancel (keys %s)", case.name, pressed, CANCEL_KEY)
            if not (await call(shell, f"keys {CANCEL_KEY}", 10.0)).ok:
                failure = "the Cancel key was not pressed"
        if now >= poll:
            status = parse_status((await call(shell, "bt stack push", 10.0)).text) or status
            if status is not None and not status.sending:
                break
            poll = now + POLL_S
        if now > deadline:
            failure = f"the send did not end in {allowed:.0f} s"
            break
        await asyncio.sleep(WATCH_S)
    if not await rx.settle(first):
        log.warning("case %s: a connection still open", case.name)
    return judge(opts, case, status, rx.links[first:], pressed=pressed, failure=failure)


def judge(opts: OppReceiveAirOptions, case: Case, status: PushStatus | None,
          links: list[Link], *, pressed: int | None, failure: str | None) -> Outcome:
    """What the player said and what reached this PC, against CASE"""
    out = Outcome(case, [failure] if failure else [], status=status)
    if status is None:
        out.reasons.append("no push status from the player")
    elif status.result != case.want:
        out.reasons.append(f"the player says {status.result}, not {case.want}")
    elif case.want == "ok" and status.files != len(case.sources):
        out.reasons.append(f"the player sent {status.files} file(s), not {len(case.sources)}")
    if not links:
        out.reasons.append("no connection came")
    for link in links:
        if link.device.upper() != opts.player.upper():
            out.reasons.append(f"a connection from {link.device}, not the player")
        out.reasons += link.server.faults
    got = [f for link in links for f in link.server.files]
    out.lines = [file_line(f) for f in got]
    if strays := sorted({f.name for f in got} - {s.name for s in case.sources}):
        out.reasons.append("files not sent: " + ", ".join(strays))
    for s in case.sources:
        mine = [f for f in got if f.name == s.name]
        want = sent_folders(case.path, f"/{CARD_DIR}/{s.rel}")
        if mine and (mine[0].folder, mine[0].origin) != want:
            out.reasons.append(f"{s.name}: folders {mine[0].folder}, {mine[0].origin}; not "
                               f"{want[0]}, {want[1]}")
        seen = ", ".join(f.outcome for f in mine) or "never offered"
        if case.want != "ok":
            if [f.outcome for f in mine] != [OUTCOME[case.want]]:
                out.reasons.append(f"{s.name}: {seen}, not {OUTCOME[case.want]} once")
        elif [f.outcome for f in mine] != ["complete"]:
            out.reasons.append(f"{s.name}: {seen}, not complete once")
        elif mine[0].length != s.size:
            out.reasons.append(f"{s.name}: Length {mine[0].length}, not {s.size}")
        elif hashlib.sha256(mine[0].body).hexdigest() != s.sha256:
            out.reasons.append(f"{s.name}: differs: "
                               + "; ".join(damage(s.local.read_bytes(), bytes(mine[0].body))))
    if case.policy.refuse_at is not None and any(
            len(f.body) < case.policy.refuse_at for f in got if f.outcome == "refused"):
        out.reasons.append(f"refused before {case.policy.refuse_at} bytes")
    if case.cancel_at is not None:
        if pressed is None:
            out.reasons.append(f"{case.cancel_at} bytes never came: Cancel not pressed")
        elif not any(link.server.aborts for link in links):
            out.reasons.append("no Abort came")
    whole = [f for f in got if f.outcome == "complete"]
    secs = sum(f.t1 - f.t0 for f in whole)
    out.kbps = sum(len(f.body) for f in whole) / 1024 / secs if secs else 0.0
    return out


async def session(opts: OppReceiveAirOptions, shell: ShellCall, cases: list[Case],
                  outcomes: list[Outcome]) -> None:
    """The receiver up, Bluetooth on on the player, then each case into
    OUTCOMES"""
    async with Receiver(opts.out, opts.channel) as rx:
        to = opts.to or rx.address()
        reply = await call(shell, "bt stack on", 60.0)
        if not reply.ok:
            raise RuntimeError(f"bt stack on: {reply.text or 'no reply'}")
        log.info("the player sends to %s (Object Push on channel %d)", to, opts.channel)
        for case in cases:
            outcomes.append(await run_case(opts, rx, shell, to, case))


def report(out: Path, cases: list[Case], outcomes: list[Outcome],
           failure: str | None) -> bool:
    lines = []
    for o in outcomes:
        s = o.status
        lines.append(f"case {o.case.name}: {'FAIL' if o.reasons else 'PASS'}; player "
                     + (f"{s.result}, {s.files} file(s)" if s else "-")
                     + (f"; {o.kbps:.1f} KiB/s" if o.kbps else "")
                     + (f"  [{'; '.join(o.reasons)}]" if o.reasons else ""))
        lines += [f"  {line}" for line in o.lines]
    (out / "cases.txt").write_text("".join(f"{line}\n" for line in lines))
    for line in lines:
        log.info("%s", line)
    failed = [o.case.name for o in outcomes if o.reasons]
    missed = [c.name for c in cases[len(outcomes):]]
    reasons = ([failure] if failure else []) + (
        [f"not run: {' '.join(missed)}"] if missed else [])
    big = [o.kbps for o in outcomes if o.case.name == "big" and o.kbps]
    log.info("RESULT: %s  cases %d  failed %s  throughput %s%s",
             "FAIL" if reasons or failed else "PASS", len(cases), " ".join(failed) or "none",
             f"{big[0]:.1f} KiB/s" if big else "-",
             f"  [{'; '.join(reasons)}]" if reasons else "")
    return not (reasons or failed)


def main(opts: OppReceiveAirOptions, shell: ShellCall, card: CardMount,
         booted: Booted) -> int:
    opts.out.mkdir(parents=True, exist_ok=True)
    with peer_logging(opts.out / "peer.log", opts.verbose):
        sources, cases = plan(opts)
        log.info("staging %d file(s), %d bytes, in the card's /%s", len(sources),
                 sum(s.size for s in sources), CARD_DIR)
        with card() as mp:
            stage(mp, sources)
        outcomes: list[Outcome] = []
        failure = None
        try:
            with booted():
                asyncio.run(session(opts, shell, cases, outcomes))
        except Exception as error:      # the receiver, the shell or the boot: the run FAILs
            failure = why(error)
        return 0 if report(opts.out, cases, outcomes, failure) else 1
