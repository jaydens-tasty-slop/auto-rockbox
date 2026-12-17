"""`arb bt-peer`: test peers for Rockbox's own Bluetooth stack
(auto_rockbox.btpeer): a virtual A2DP sink or HID device, or both at once,
or a phone sending files, against the simulator, and this PC's adapter as a
sink, a headset or a file receiver (BlueZ) for a player; `arb yp3 bt-peer
hid`, `oppsend` and `oppreceive`: the adapter as an input device, a file
sender or a file receiver for a player on its dev shell.

    [targets.yp3]
    bt_address = "AA:BB:CC:DD:EE:FF"    # the player's BD_ADDR (yp3 bt-peer hid)

    [bluetooth]
    player = "AA:BB:CC:DD:EE:FF"    # a player's BD_ADDR for the host commands (pcheadset)
    adapter = "usb:VID:PID"         # this PC's adapter as a Bumble transport (pcheadset,
                                    # yp3 bt-peer hid); Bumble takes it from BlueZ
    sim_hci = "127.0.0.1:6402"      # where the virtual controller serves the simulator
    capture_sink = "arb_bt_capture" # the null sink pcsink makes, records and removes

    [bluetooth.sim_buttons]         # the simulator target's button-target.h (hid --sim);
    up = 1                          # these are the defaults
    down = 2
    left = 4
    right = 8
    pad_shift = 13                  # BUTTON_PAD_SHIFT

The Bumble peers need the optional dependency (`uv sync --extra bt`);
pcsink does not. pcheadset and yp3 bt-peer hid take the adapter's lease and
its use lock (btpeer.adapter_lent): they refuse while a torture run has
either.
"""

from __future__ import annotations

import argparse
import re
from argparse import Namespace
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from dataclasses import fields
from pathlib import Path

from .. import card
from ..btpeer import adapter_lent, need_bumble
from ..btpeer.hidkeys import KINDS, SimButtons, keys_for
from ..btpeer.options import (
    HCI,
    HID_ADDRESS,
    OPP_ADDRESS,
    OPP_AIR_CASES,
    RECEIVER_ADDRESS,
    SINK_ADDRESS,
    STACK_ADDRESS,
    HeadsetOptions,
    HidOptions,
    OppAirOptions,
    OppOptions,
    OppReceiveAirOptions,
    OppReceiveOptions,
    PcReceiveOptions,
    PcSinkOptions,
    SinkHidOptions,
    SinkOptions,
    StackSettings,
    parse_steps,
)
from ..errors import UsageError
from ..registry import Arg, Context, arg, command, group
from ..workspace import ConfigError


def _bounded(lo: int, hi: int) -> Callable[[str], int]:
    def check(text: str) -> int:
        v = int(text)
        if not lo <= v <= hi:
            raise argparse.ArgumentTypeError(f"{v} is not in {lo}..{hi}")
        return v
    check.__name__ = f"integer {lo}..{hi}"
    return check


def _setting(ctx: Context, given: str | None, key: str, what: str, flag: str) -> str:
    value = given or ctx.ws.section("bluetooth").get(key)
    if not isinstance(value, str):
        raise ConfigError(f"no {flag} given and no [bluetooth] {key} ({what})")
    return value


def _hci(ctx: Context, given: str | None) -> str:
    return given or ctx.ws.section("bluetooth").string("sim_hci", HCI)


def _out(ctx: Context, given: Path | None, name: str) -> Path:
    return given or ctx.ws.build_dir / name


def _presses(kind: str, text: str) -> list[str]:
    keys = text.split()
    have = keys_for(kind)
    bad = [k for k in keys if k not in have]
    if bad:
        raise UsageError(f"{kind} has no key {', '.join(bad)} (it has {' '.join(have)})")
    return keys


def _sim_buttons(ctx: Context) -> SimButtons:
    s = ctx.ws.section("bluetooth", "sim_buttons")
    d = SimButtons()
    return SimButtons(**{f.name: s.integer(f.name, getattr(d, f.name)) for f in fields(d)})


def sink_cmd(ctx: Context, args: Namespace) -> int:
    """A virtual A2DP sink with an AVRCP controller (and, with --hf, an HFP
    hands-free unit) against the stack under test in the simulator: two
    Bumble controllers on one link, A served to the simulator as H4 over
    TCP ($ROCKBOX_BT_HCI), the sink on B. Strict as a real headset; it
    judges the stream (tone, dropouts, stalls, rate, RTP/SBC problems,
    stack violations) after --seconds of audio. Exit 0: PASS. Start the
    simulator once it is up, e.g. in its build directory:

        SDL_VIDEODRIVER=offscreen SDL_AUDIODRIVER=dummy ROCKBOX_BT_HCI=127.0.0.1:6402 \\
          ROCKBOX_BT_TEST="connect=F0:F0:F0:F0:F0:02 play=/tone.mp3 off=72" ./rockboxui

    Outputs in OUT: peer.log, stream.sbc, stream.wav, keys.json,
    hci-stack.btsnoop."""
    need_bumble()
    from ..btpeer import sink  # noqa: PLC0415
    opts = SinkOptions(
        out=_out(ctx, args.out, "bt-peer"), hci=_hci(ctx, args.hci),
        stack=StackSettings(args.stack_address, args.acl_size, args.acl_count, args.acl_rate,
                            eir=not args.no_eir),
        sink_address=args.sink_address, mtu=args.mtu, connect=args.connect,
        computer=args.computer,
        connect_delay=args.connect_delay, connect_timeout=args.connect_timeout,
        sink_central=args.sink_central, sink_no_switch=args.sink_no_switch,
        configure=args.configure, keys=parse_steps(args.keys or ""),
        abs_volume=args.abs_volume, suspend=args.suspend, disconnect=args.disconnect,
        hf=args.hf, hf_apple=args.hf_apple, hf_connect=args.hf_connect,
        drop_discover=args.drop_discover, drop_avdtp_open=args.drop_avdtp_open,
        drop_avrcp=args.drop_avrcp, avrcp_query=args.avrcp_query, seconds=args.seconds,
        expect_freq=args.expect_freq, exit_after=args.exit_after, sdp=args.sdp,
        allow_unencrypted=args.allow_unencrypted, forget=args.forget, verbose=args.verbose,
        trace=args.trace)
    return sink.main(opts)


def _hid_options(ctx: Context, args: Namespace) -> HidOptions:
    """The options both HID commands have"""
    return HidOptions(
        out=_out(ctx, args.out, "bt-hidpeer"), kind=args.kind,
        press=_presses(args.kind, args.press), connect=args.connect,
        connect_delay=args.connect_delay, step=args.step, hold=args.hold, rate=args.rate,
        refuse_boot=args.refuse_boot, legacy=args.legacy, type_delay=args.type_delay,
        just_works=args.just_works, silent=args.silent, unplug=args.unplug,
        timeout=args.timeout, forget=args.forget, verbose=args.verbose)


def hid_cmd(ctx: Context, args: Namespace) -> int:
    """A virtual DualShock 4 or keyboard against the stack's HID host in the
    simulator (controller B; controller A served as H4 over TCP). Without
    --connect the stack scans and connects to it; with --connect it pages
    the stack, as a paired device does. Once both HID channels are up it
    presses --press, one key each --step s. With --sim DIR it starts the
    simulator there ($ROCKBOX_BT_TEST "on=2 scan connect=DEVICE"; its log in
    OUT/sim.log) and compares the buttons the simulator holds with the
    presses ([bluetooth.sim_buttons]). Exit 0: PASS. Outputs in OUT:
    peer.log, sim.log, keys.json, hci-stack.btsnoop, shotNN.png (--shots)."""
    need_bumble()
    from ..btpeer import hid  # noqa: PLC0415
    opts = _hid_options(ctx, args)
    opts.hci = _hci(ctx, args.hci)
    opts.stack = StackSettings(args.stack_address)
    opts.device_address, opts.sim, opts.shots = args.device_address, args.sim, args.shots
    opts.buttons = _sim_buttons(ctx)
    opts.trace = args.trace
    return hid.main(opts)


def sinkhid_cmd(ctx: Context, args: Namespace) -> int:
    """Multipoint: the virtual sink (controller B) and a virtual DualShock 4
    or keyboard (controller C) connected to the stack at once (controller A
    served as H4 over TCP). The simulator, started in --sim, scans, connects
    the sink and plays a 1 kHz tone (made in its simdisk if missing), then
    connects the device; the device presses --press beside the stream, is
    disconnected and comes back (the simulator pages it, or with --pad-pages
    the device pages the stack: a BT_SCAN_WHILE_LINKED build), its link is
    lost and the stack leaves it alone beside the sink until it comes back
    the same way; then the sink's link is lost, the device stays up and the
    stack pages the sink again; at last the sink disconnects, the device's
    link is lost and the stack pages it again. The stream until
    then is judged as a sink run's, the keys as hid --sim's. Exit 0: PASS.
    Outputs in OUT: peer.log, sim.log, stream.sbc, stream.wav,
    hci-stack.btsnoop, keys.json (the device's), sink/keys.json."""
    need_bumble()
    from ..btpeer import sinkhid  # noqa: PLC0415
    return sinkhid.main(SinkHidOptions(
        out=_out(ctx, args.out, "bt-sinkhid"), sim=args.sim, hci=_hci(ctx, args.hci),
        stack=StackSettings(args.stack_address), sink_address=args.sink_address,
        device_address=args.device_address, kind=args.kind,
        press=_presses(args.kind, args.press), step=args.step, pad_at=args.pad_at,
        drop_at=args.drop_at, back_at=args.back_at, relink_at=args.relink_at,
        pad_pages=args.pad_pages,
        timeout=args.timeout, forget=args.forget, verbose=args.verbose, trace=args.trace,
        buttons=_sim_buttons(ctx)))


def _size(text: str) -> int:
    """123, 300K, 5M (binary units)"""
    m = re.fullmatch(r"(\d+)([KM]?)", text.strip().upper())
    if not m:
        raise argparse.ArgumentTypeError(f"{text!r}: bytes, or with K or M")
    return int(m.group(1)) << {"": 0, "K": 10, "M": 20}[m.group(2)]


def oppsend_cmd(ctx: Context, args: Namespace) -> int:
    """A virtual phone (its own controller; controller A served as H4 over
    TCP) sends files to the stack's object push server in the simulator,
    which it starts in --sim: Bluetooth on and discoverable, each offer
    answered --answer (none: its screen times out to No, and no key may be
    pressed; --press-once S: one press S s after the offer; --backlight S:
    the screen goes dark S s after a key). The phone finds
    the stack by inquiry, pages and pairs, looks up the Object Push channel
    over SDP, opens it, connects OBEX and puts each file (FILE..., and
    --make SIZE random ones), then disconnects. --cancel-at N: the
    simulator cancels each file N bytes in; --abort-at N: the phone aborts
    it. The files that should arrive must be whole in simdisk/Downloads
    under the name the apps give them (" (1)" when taken); nothing may be
    left of the others; the run deletes what it put there (--keep: not).
    --reconnect-at N: the phone breaks the first file off with a new
    Connect that far in. --shutdown-at N: the simulator shuts down that far
    into a file. --sniff SLOTS: the phone asks for sniff mode around each
    file and between an accepted file's packets: the stack must take the
    link out of sniff for the file and refuse sniff until it ends.
    --auto-accept: the simulator takes the files of a sender paired before
    their link without asking: no key may be pressed for those, one must be
    for a file on a link paired on it; --relink: each file on a link of
    its own, paged anew (with --forget, the first pairs, the rest come
    paired). --sink: the virtual sink streams a 1 kHz tone first; taking a file
    stops playback, so the stream must stop at the first
    answer, and is judged as a sink run's up to there. Prints the
    throughput. Exit 0: PASS. Outputs in OUT: peer.log, sim.log,
    files.txt, hci-stack.btsnoop, keys.json; with --sink stream.sbc,
    stream.wav, sink/keys.json."""
    need_bumble()
    from ..btpeer import opp  # noqa: PLC0415
    if not args.file and not args.make:
        raise UsageError("nothing to send: give FILE... or --make SIZE")
    if args.answer != "yes" and (args.cancel_at is not None or args.shutdown_at is not None):
        raise UsageError("--cancel-at and --shutdown-at need --answer yes")
    if args.answer == "none" and args.press_once is not None:
        raise UsageError("--press-once needs --answer yes or no")
    if args.auto_accept and args.answer != "yes":
        raise UsageError("--auto-accept needs --answer yes")
    for f in args.file:
        if not f.is_file():
            raise UsageError(f"{f}: no such file")
    return opp.main(OppOptions(
        out=_out(ctx, args.out, "bt-oppsend"), sim=args.sim, files=list(args.file),
        make=args.make or [], pattern=args.pattern, squeeze=args.squeeze,
        hci=_hci(ctx, args.hci),
        stack=StackSettings(args.stack_address, acl_rate=args.acl_rate,
                            rx_frag=args.rx_frag, rx_fuzz=args.rx_fuzz),
        sender_address=args.sender_address, answer=args.answer,
        press_once=args.press_once, backlight=args.backlight, cancel_at=args.cancel_at,
        abort_at=args.abort_at, shutdown_at=args.shutdown_at,
        reconnect_at=args.reconnect_at, sniff=args.sniff, auto_accept=args.auto_accept,
        relink=args.relink, frame_size=args.frame_size,
        discoverable=args.discoverable, sink=args.sink, sink_address=args.sink_address,
        timeout=args.timeout, keep=args.keep, forget=args.forget, verbose=args.verbose,
        trace=args.trace))


def oppreceive_cmd(ctx: Context, args: Namespace) -> int:
    """The simulator, started here from --sim, sends files to a virtual
    computer (its own controller; controller A served as H4 over TCP), as
    the file browser's "Send via Bluetooth" does once the computer is
    picked: it pages and pairs, finds the computer's Object Push channel
    over SDP, connects OBEX and puts each file, then disconnects. The files
    (--make SIZE, random or --pattern) go into a folder of their own in
    simdisk; the simulator sends the one file, or with --folder the folder.
    The computer answers --answer (no: Forbidden to each file's first
    packet), takes packets up to --max-packet, may give a --connection-id,
    and with --drop-at N loses the link once N bytes came (--refuse-at N:
    refuses a file once N bytes of it came); --cancel-at N: the simulator
    cancels a file once N bytes of it went. Checks: what the
    computer kept is byte-identical (a damaged copy's runs named), each
    file's result in the simulator's lines (ok; declined; cancelled, with an
    Abort; failed; lost or failed), no request over the largest packet, each with
    the ConnectionID, and no HCI/L2CAP violations. With --receiver-sim DIR
    a second simulator receives instead (on controller B, port + 1):
    --answer is its files=, --drop-at N powers it off N bytes into a file,
    and what it saved must be byte-identical, in its simdisk's Downloads
    below the folders it was sent in; with --save-to sender, in the
    sender's own folders (that takes a sender paired before: a run
    without --forget after one with it). The computer checks the folder
    headers each file came with.
    Exit 0: PASS. Outputs in OUT: peer.log, sim.log, files.txt, received/,
    hci-stack.btsnoop, keys.json; receiver/ with --receiver-sim."""
    need_bumble()
    from ..btpeer import oppreceive  # noqa: PLC0415
    if not args.make:
        raise UsageError("nothing to send: give --make SIZE")
    if len(args.make) > 1 and not args.folder:
        raise UsageError("several files go as their folder: give --folder")
    if sum(x is not None for x in (args.cancel_at, args.drop_at, args.refuse_at)) + (
            args.answer == "no") > 1:
        raise UsageError("one of --answer no, --cancel-at, --drop-at and --refuse-at")
    if args.receiver_sim and (args.max_packet != 0xFFFF or args.connection_id is not None
                              or args.refuse_at is not None):
        raise UsageError("--max-packet, --connection-id and --refuse-at are the computer's, "
                         "not --receiver-sim's")
    if args.save_to != "downloads" and not args.receiver_sim:
        raise UsageError("--save-to is the receiving simulator's: give --receiver-sim")
    if args.receiver_sim and args.receiver_sim.resolve() == args.sim.resolve():
        raise UsageError("--receiver-sim needs a build directory of its own (a copy of "
                         "--sim's)")
    return oppreceive.main(OppReceiveOptions(
        out=_out(ctx, args.out, "bt-oppreceive"), sim=args.sim, make=args.make,
        pattern=args.pattern, folder=args.folder, squeeze=args.squeeze,
        hci=_hci(ctx, args.hci),
        stack=StackSettings(args.stack_address, acl_rate=args.acl_rate,
                            rx_frag=args.rx_frag),
        receiver_address=args.receiver_address, answer=args.answer,
        max_packet=args.max_packet, connection_id=args.connection_id,
        cancel_at=args.cancel_at, drop_at=args.drop_at, refuse_at=args.refuse_at,
        timeout=args.timeout,
        keep=args.keep, forget=args.forget, verbose=args.verbose, trace=args.trace,
        receiver_sim=args.receiver_sim, save_to=args.save_to))


def hid_air_cmd(ctx: Context, args: Namespace) -> int:
    """This PC's adapter (Bumble over raw USB; BlueZ loses it meanwhile, so
    nothing may be connected to BlueZ) as a DualShock 4 or keyboard for the
    player, which runs a dev build with its USB shell. The shell turns
    Bluetooth on, scans and connects to the adapter (with --connect the
    adapter pages the player); the presses are checked against the key
    states the player's log shows ("bt: hid keys"). --stay S: then S s more
    connected, the link and the player's health polled; --play FILE: the
    player plays FILE meanwhile. Exit 0: PASS. Outputs in OUT: peer.log,
    keys.json, hci-adapter.btsnoop."""
    need_bumble()
    from ..btpeer import hid  # noqa: PLC0415
    adapter = _setting(ctx, args.adapter, "adapter", "a Bumble transport, usb:VID:PID",
                       "--adapter")
    player = args.addr or ctx.t.conf.get("bt_address")
    if not isinstance(player, str):
        raise ConfigError(f"no --addr given and no [targets.{ctx.t.name}] bt_address "
                          "(its BD_ADDR)")
    opts = _hid_options(ctx, args)
    opts.stay, opts.play = args.stay, args.play
    with adapter_lent(ctx.t.player):
        return hid.main_air(opts, ctx.t.shell(), adapter, player)


def oppsend_air_cmd(ctx: Context, args: Namespace) -> int:
    """This PC sends files to the player (a dev build with its USB shell,
    Bluetooth on, paired with this PC) through BlueZ's RFCOMM socket, as a
    computer's "send via Bluetooth" does: no obexd, no Bumble, the adapter
    stays BlueZ's. Each offer is answered on the player with a key through
    the shell (--answer yes: S, no: L), until the answer comes (none: no
    key, each offer must time out to No). Prints each
    file's KiB/s and SHA-256. --read-back: the player then boots --image
    (default its configured dev build) as USB storage and each file that
    should have arrived must hash the same in /Downloads (deleted after,
    --keep: left). Exit 0: PASS. Outputs in OUT: peer.log, files.txt."""
    from ..btpeer import oppair  # noqa: PLC0415
    player = args.addr or ctx.t.conf.get("bt_address")
    if not isinstance(player, str):
        raise ConfigError(f"no --addr given and no [targets.{ctx.t.name}] bt_address "
                          "(its BD_ADDR)")
    if not args.file and not args.make:
        raise UsageError("nothing to send: give FILE... or --make SIZE")
    for f in args.file:
        if not f.is_file():
            raise UsageError(f"{f}: no such file")
    opts = OppAirOptions(out=_out(ctx, args.out, "bt-oppsend"), player=player,
                         files=list(args.file), make=args.make or [], pattern=args.pattern,
                         channel=args.channel,
                         answer=args.answer, abort_at=args.abort_at, keep=args.keep,
                         verbose=args.verbose)

    @contextmanager
    def mounted() -> Generator[Path]:
        with ctx.t.mass_storage(args.seconds, args.image) as dev, card.mounted(dev) as mp:
            yield mp
    return oppair.main(opts, ctx.t.shell(), mounted if args.read_back else None)


def pcreceive_cmd(ctx: Context, args: Namespace) -> int:
    """This PC's adapter takes files sent to it by object push, as a
    computer's "receive files" does, through BlueZ with no obexd: the
    system's Python (dbus-python) registers an Object Push profile on RFCOMM
    channel --channel (BlueZ adds its SDP record; no pairing or
    authorization asked) and unregisters it when the run ends, Ctrl-C and
    errors too. Each file is taken (--answer yes), refused at its offer
    (no) or refused once --refuse-at bytes of it came. Send from the player
    (Send via Bluetooth, this PC). Prints each file's size, ms, KiB/s and
    SHA-256; complete files go into OUT/received. Runs --seconds (0: until
    Ctrl-C). Exit 0: PASS (every request well formed). Outputs in OUT:
    peer.log, bluez.log, received/, files.txt. A player this adapter is
    not paired with: BlueZ refuses its page (Connection Complete 0x0F)
    unless the adapter is discoverable, and its pairing needs an agent
    that accepts (bluetoothctl's)."""
    from ..btpeer import pcreceive  # noqa: PLC0415
    return pcreceive.main(PcReceiveOptions(
        out=_out(ctx, args.out, "bt-pcreceive"), channel=args.channel, answer=args.answer,
        refuse_at=args.refuse_at, seconds=args.seconds, verbose=args.verbose))


def oppreceive_air_cmd(ctx: Context, args: Namespace) -> int:
    """The player (a dev build, paired with this PC) sends files to this
    PC's adapter as Send via Bluetooth does, started on its dev shell (`bt
    stack send`), and this PC takes them as bt-peer pcreceive does. The
    files go on the card first (its /arb-oppreceive, over USB mass
    storage); then --elf boots with its shell and Bluetooth on, and the
    cases run on that boot: one (--size), big (--big) and folder (three
    files) must arrive whole, hashed against the card's files; decline:
    refused at the offer; refuse: refused --at bytes into the big file;
    cancel: Cancel on the player (Left) once --at bytes of it came, an
    Abort. Each case also checks the player's push result. The player then
    goes back to ROM USB. Exit 0: PASS. Outputs in OUT: peer.log, bluez.log,
    files/, received/, cases.txt."""
    from ..btpeer import oppreceiveair  # noqa: PLC0415
    from ..targets.yp3 import Yp3  # noqa: PLC0415
    from ..targets.yp3.checks import Checks, shell_boot  # noqa: PLC0415
    t = ctx.t
    assert isinstance(t, Yp3)
    player = args.addr or t.conf.get("bt_address")
    if not isinstance(player, str):
        raise ConfigError(f"no --addr given and no [targets.{t.name}] bt_address (its BD_ADDR)")
    if args.at >= args.big:
        raise UsageError(f"--at {args.at} is not inside the big file ({args.big} bytes)")
    elf = args.elf or t.default_elf
    sh = t.shell(elf)

    @contextmanager
    def mounted() -> Generator[Path]:
        with t.mass_storage(300, args.elf) as dev, card.mounted(dev) as mp:
            yield mp
    return oppreceiveair.main(
        OppReceiveAirOptions(out=_out(ctx, args.out, "bt-oppreceive-air"), player=player,
                             cases=args.case, size=args.size, big=args.big, at=args.at,
                             pattern=args.pattern, to=args.to, channel=args.channel,
                             verbose=args.verbose),
        sh, mounted,
        lambda: shell_boot(t, Checks(sh, usb_port=lambda: t.usb_port), elf, args.seconds))


def pcsink_cmd(ctx: Context, args: Namespace) -> int:
    """This PC's adapter as the player's A2DP sink, through BlueZ: a
    bluetoothctl agent makes it discoverable and pairable, answers its
    prompts with yes and trusts the device named --name...; a null sink is
    the default sink meanwhile (so nothing plays on the speakers). Once the
    player's stream appears, --seconds s of it are recorded and analysed:
    level, tone and purity per second, dropouts. On the player: Bluetooth
    on, connect to the adapter address this prints, the Bluetooth sink,
    then play a tone. Outputs in OUT: bluetoothctl.log, stream.wav."""
    from ..btpeer import pcsink  # noqa: PLC0415
    capture = args.capture_sink or ctx.ws.section("bluetooth").string("capture_sink",
                                                                      "arb_bt_capture")
    pcsink.main(PcSinkOptions(out=_out(ctx, args.out, "bt-pcsink"), seconds=args.seconds,
                              wait=args.wait, name=args.name, agent=args.agent,
                              capture_sink=capture))
    return 0


def _range(text: str) -> tuple[float, float]:
    a, _, b = text.partition(":")
    try:
        return float(a), float(b or a)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r}: S or A:B") from None


def pcheadset_cmd(ctx: Context, args: Namespace) -> int:
    """This PC's adapter (Bumble over raw USB; BlueZ loses it meanwhile) as
    a headset that pages the player cycle after cycle, as a Sony WH-1000XM3
    does at each power-on: page, authenticate (Just Works the first time),
    encrypt, ask for the peripheral role --switch-after s after the page,
    query SDP, leave AVDTP to the player; a cycle passes once --play s of
    media arrived. With --lose-share the headset vanishes once the music
    plays (no detach: a supervision timeout at the player) and waits for the
    player's page; --relose-share of those pages vanish again before the
    stream. On the player: Bluetooth on and music playing to the Bluetooth
    sink. OUT/cycles.txt has one line per cycle (result, stage:seconds,
    notes); the exit status does not judge them. Also OUT/headset.log,
    hci.btsnoop, keys.json."""
    need_bumble()
    from ..btpeer import pcheadset  # noqa: PLC0415
    opts = HeadsetOptions(
        out=_out(ctx, args.out, "bt-pcheadset"),
        adapter=_setting(ctx, args.adapter, "adapter", "a Bumble transport, usb:VID:PID",
                         "--adapter"),
        player=_setting(ctx, args.addr, "player", "its BD_ADDR", "--addr"),
        name=args.name, cycles=args.cycles, switch_after=args.switch_after,
        switch_share=args.switch_share, deadline=args.deadline, min_packets=args.min_packets,
        play=args.play, gap=args.gap, repage_wait=args.repage_wait,
        lose_share=args.lose_share, relose_share=args.relose_share, seed=args.seed)
    with adapter_lent(None), suppress(KeyboardInterrupt):     # Ctrl-C ends the cycles
        pcheadset.main(opts)
    return 0


# ---------------------------------------------------------------- arguments

def _out_arg(name: str) -> Arg:
    return arg("--out", type=Path, help=f"output directory (default <paths.build>/{name})")


_HCI = arg("--hci", metavar="HOST:PORT", help="the H4 server the simulator connects to "
           f"(HOST _: every interface; default [bluetooth] sim_hci, {HCI})")
_STACK = arg("--stack-address", default=STACK_ADDRESS,
             help=f"controller A's address, the stack's (default {STACK_ADDRESS})")
_LOGGING = [arg("-v", "--verbose", action="store_true", help="Bumble's debug log too"),
            arg("--trace", action="store_true", help="log controller A's HCI traffic")]
_PATTERN = arg("--pattern", action="store_true",
               help="--make files hold a counter (each 32-bit little-endian word is its "
               "offset), not random bytes: a damaged run tells where it came from")
_FORGET = arg("--forget", action="store_true", help="delete the stored link keys first "
              "(hid over the air: the player forgets the adapter too)")
_ADAPTER = arg("--adapter", help="this PC's adapter, a Bumble transport such as usb:VID:PID "
               "(default [bluetooth] adapter)")
_ADDR = arg("--addr", help="the player's BD_ADDR (default [bluetooth] player)")
_TARGET_ADDR = arg("--addr", help="the player's BD_ADDR (default [targets.NAME] bt_address)")

_HID_COMMON = [
    arg("--kind", choices=sorted(KINDS), default="ds4", help="the device (default ds4)"),
    arg("--press", default="", metavar='"KEY ..."',
        help="keys pressed once both channels are up: up down left right a b l1 r1 menu "
        "view home; a ds4 also x y l2 r2 and sup sdown sleft sright (its left stick)"),
    arg("--connect", action="store_true", help="the device pages the stack and opens its "
        "channels, as a paired one does (pair without it first); the presses then reach the "
        "menus (UP then A selects the last item: shut down)"),
    arg("--connect-delay", type=float, default=5.0, metavar="S"),
    arg("--step", type=float, default=1.0, metavar="S", help="between presses (default 1)"),
    arg("--hold", type=float, default=0.15, metavar="S", help="each press (default 0.15: "
        "under the 0.3 s key repeat, so a press moves a menu one step)"),
    arg("--rate", type=float, metavar="N", help="ds4 reports per second until the host sets "
        "the interval (default 1000; a keyboard sends on change only)"),
    arg("--refuse-boot", action="store_true", help="keyboard: refuse SET_PROTOCOL (boot) but "
        "send the boot layout anyway, as cheap keyboards do"),
    arg("--legacy", action="store_true", help="keyboard: no Secure Simple Pairing: it types "
        "the PIN the stack shows (over the air only)"),
    arg("--type-delay", type=float, default=0.0, metavar="S",
        help="keyboard: type the code S s after the stack shows it"),
    arg("--just-works", action="store_true",
        help="keyboard: NoInputNoOutput, so no passkey (some keyboards are)"),
    arg("--silent", action="store_true",
        help="with --connect: open no channels (the stack should drop the link)"),
    arg("--unplug", action="store_true",
        help="send a virtual cable unplug at the end (the stack should forget the device)"),
    arg("--timeout", type=float, default=40.0, metavar="S",
        help="for the HID channels to come up (default 40)"),
    _FORGET, _out_arg("bt-hidpeer"),
]

group("bt-peer", help="Bluetooth test peers: virtual sink or HID device (or both) against "
      "the simulator, this PC's adapter as a sink or headset for a player")

command("bt-peer sink", target=False, help="virtual A2DP sink + AVRCP controller against "
        "the simulator", args=[
    _HCI, _STACK,
    arg("--sink-address", default=SINK_ADDRESS, help=f"the sink's (default {SINK_ADDRESS})"),
    arg("--acl-size", type=int, default=1021, help="controller A's ACL buffer size"),
    arg("--acl-count", type=int, default=8, help="controller A's ACL buffer count"),
    arg("--acl-rate", type=int, default=1000, metavar="KBIT", help="air rate that frees "
        "controller A's ACL buffers (0: at once; default 1000)"),
    arg("--mtu", type=int, default=672, help="the sink's L2CAP MTU for AVDTP channels"),
    arg("--no-eir", action="store_true", help="controller A refuses Write_Inquiry_Mode(2): "
        "no EIR, the stack must ask for names"),
    arg("--connect", action="store_true", help="the sink pages the stack"),
    arg("--computer", action="store_true", help="the sink has a computer's class of device, "
        "as a PC sink (the stack takes a computer that pages it as a peer, unless it was its "
        "headset before)"),
    arg("--connect-delay", type=float, default=3.0, metavar="S"),
    arg("--connect-timeout", type=float, default=60.0, metavar="S"),
    arg("--sink-central", action="store_true",
        help="accept the stack's page as central, as BlueZ does"),
    arg("--sink-no-switch", action="store_true",
        help="--connect without allowing a role switch"),
    arg("--configure", action="store_true",
        help="with --connect: the sink configures and opens the stream"),
    arg("--keys", metavar='"T:KEY ..."', help="timed steps, T s after the stream starts: "
        "AVRCP keys (play pause stop next previous volup voldown ffwd rewind), vol=N, "
        "batt=N, rate=KBIT, nodiscover=N, noopen=N, lose"),
    arg("--abs-volume", type=_bounded(0, 127), metavar="V",
        help="the sink has AVRCP absolute volume, starting at V (0..127)"),
    arg("--suspend", type=float, metavar="T",
        help="the sink sends AVDTP SUSPEND T s after the stream starts"),
    arg("--disconnect", type=float, metavar="T",
        help="the sink disconnects T s after the stream starts"),
    arg("--hf", type=_bounded(0, 100), metavar="PERCENT",
        help="the sink is also an HFP hands-free unit reporting this battery level"),
    arg("--hf-apple", action="store_true",
        help="with --hf: report the battery with AT+XAPL/AT+IPHONEACCEV"),
    arg("--hf-connect", action="store_true",
        help="with --hf: the sink opens the HFP link once the stream is open"),
    arg("--drop-discover", type=int, default=0, metavar="N",
        help="leave the stack's first N AVDTP DISCOVERs unanswered"),
    arg("--drop-avdtp-open", type=int, default=0, metavar="N",
        help="leave the stack's first N AVDTP L2CAP connection requests unanswered"),
    arg("--drop-avrcp", type=int, default=0, metavar="N",
        help="leave the stack's first N AVRCP commands unanswered"),
    arg("--avrcp-query", action="store_true",
        help="also send GetCapabilities, GetPlayStatus and RegisterNotification"),
    arg("--seconds", type=float, default=60.0, help="audio to receive (default 60)"),
    arg("--expect-freq", type=float, default=1000.0, metavar="HZ",
        help="the tone the stream should carry (default 1000)"),
    arg("--exit-after", action=argparse.BooleanOptionalAction, default=True,
        help="exit after the report (--no-exit-after: keep serving)"),
    arg("--sdp", action="store_true", help="log the stack's SDP records"),
    arg("--allow-unencrypted", action="store_true",
        help="accept AVDTP and AVCTP on an unencrypted link"),
    _FORGET, _out_arg("bt-peer"), *_LOGGING,
])(sink_cmd)

command("bt-peer hid", target=False, help="virtual DualShock 4 or keyboard against the "
        "simulator", args=[
    *_HID_COMMON, _HCI, _STACK,
    arg("--device-address", default=HID_ADDRESS, help=f"the device's (default {HID_ADDRESS})"),
    arg("--sim", type=Path, metavar="DIR", help="start the simulator in this build directory "
        "(one with the stack's HID host and BUTTON_PAD_*: build it from master; its "
        "simdisk/.rockbox/bluetooth.dat keeps pairings between runs) and check the buttons "
        "it logs (without it, start it yourself)"),
    arg("--shots", action="store_true",
        help="with --sim: a screenshot after each release (OUT/shotNN.png)"),
    *_LOGGING,
])(hid_cmd)

command("bt-peer sinkhid", target=False, help="virtual sink and HID device at once "
        "against the simulator (multipoint)", args=[
    arg("--sim", type=Path, required=True, metavar="DIR",
        help="the simulator build directory to start (its simdisk/.rockbox/bluetooth.dat "
        "keeps pairings between runs)"),
    _HCI, _STACK,
    arg("--sink-address", default=SINK_ADDRESS, help=f"the sink's (default {SINK_ADDRESS})"),
    arg("--device-address", default=HID_ADDRESS, help=f"the device's (default {HID_ADDRESS})"),
    arg("--kind", choices=sorted(KINDS), default="ds4", help="the device (default ds4)"),
    arg("--press", default="up down up down", metavar='"KEY ..."',
        help="keys pressed in each round (default up down up down: they only move the "
        "simulator's menu cursor)"),
    arg("--step", type=float, default=1.0, metavar="S", help="between presses (default 1)"),
    arg("--pad-at", type=float, default=8.0, metavar="S",
        help="the simulator connects the device S s after its scan (default 8)"),
    arg("--drop-at", type=float, default=20.0, metavar="S",
        help="...disconnects it (default 20)"),
    arg("--back-at", type=float, default=24.0, metavar="S",
        help="...connects it again (default 24)"),
    arg("--relink-at", type=float, default=44.0, metavar="S",
        help="...and again after its loss, which the stack leaves alone beside the sink "
        "(default 44)"),
    arg("--pad-pages", action="store_true", help="the device pages the stack to come back, "
        "not the simulator it (a build with BT_SCAN_WHILE_LINKED)"),
    arg("--timeout", type=float, default=30.0, metavar="S", help="for each phase (default 30)"),
    _FORGET, _out_arg("bt-sinkhid"), *_LOGGING,
])(sinkhid_cmd)

command("bt-peer oppsend", target=False, help="virtual phone sending files to the "
        "simulator's object push server (OBEX)", args=[
    arg("file", nargs="*", type=Path, metavar="FILE", help="files to send, in order"),
    arg("--sim", type=Path, required=True, metavar="DIR",
        help="the simulator build directory to start (its simdisk/.rockbox/bluetooth.dat "
        "keeps pairings between runs; files arrive in simdisk/Downloads)"),
    arg("--make", type=_size, action="append", metavar="SIZE",
        help="also send a file of SIZE random bytes (123, 300K, 5M; the same bytes each "
        "run, kept in OUT); may repeat"),
    _PATTERN,
    arg("--squeeze", type=_size, default=0, metavar="N",
        help="the simulator holds N bytes of buflib from boot: a smaller transfer buffer "
        "(its receive ring and stage)"),
    arg("--answer", choices=("yes", "no", "none"), default="yes",
        help="the simulator's answer to each offer (none: its screen times out to No "
        "after 30 s; default yes)"),
    arg("--press-once", type=int, metavar="S",
        help="answer with one press only, S s after each offer (default: a press a "
        "second until answered)"),
    arg("--backlight", type=int, metavar="S",
        help="the simulator's backlight goes off S s after a key (offers come on a dark "
        "screen; default as set)"),
    arg("--cancel-at", type=_size, metavar="N",
        help="the simulator cancels each file once N bytes are in"),
    arg("--abort-at", type=_size, metavar="N",
        help="the phone aborts each file once it sent N bytes"),
    arg("--reconnect-at", type=_size, metavar="N",
        help="the phone sends a new Connect once it sent N bytes of the first file (it "
        "goes; the others must arrive whole)"),
    arg("--shutdown-at", type=_size, metavar="N",
        help="the simulator shuts down once N bytes of a file are in (nothing of it may "
        "be left)"),
    arg("--sniff", type=int, default=0, metavar="SLOTS",
        help="the phone asks for sniff mode (this interval) before each file, between "
        "an accepted file's packets and after the last: the stack must take the link out "
        "of sniff when it takes a file, refuse sniff until the file ends, then allow it"),
    arg("--auto-accept", action="store_true",
        help="the simulator takes files from paired senders without asking (the setting); "
        "a file on a link paired on it still needs its key"),
    arg("--relink", action="store_true",
        help="the phone puts each file on a link of its own, disconnecting and paging "
        "again between files"),
    arg("--frame-size", type=int, default=1000, metavar="N1",
        help="the RFCOMM frame size the phone asks for (default 1000)"),
    arg("--discoverable", type=float, default=120.0, metavar="S",
        help="the simulator makes the stack discoverable for S s (default 120)"),
    arg("--sink", action="store_true",
        help="the virtual sink streams a tone from the simulator first; it must stop when "
        "a file is taken"),
    _HCI, _STACK,
    arg("--acl-rate", type=int, default=1000, metavar="KBIT", help="air rate that paces "
        "the phone's and controller A's ACL packets (0: at once; default 1000)"),
    arg("--rx-frag", type=int, default=0, metavar="N",
        help="controller A gives the stack ACL data in pieces of at most N bytes (the "
        "YP3's driver: 512; default its buffer size)"),
    arg("--rx-fuzz", type=int, metavar="SEED",
        help="...and cuts each PDU at up to two random points too (seeded)"),
    arg("--sender-address", default=OPP_ADDRESS, help=f"the phone's (default {OPP_ADDRESS})"),
    arg("--sink-address", default=SINK_ADDRESS, help=f"the sink's (default {SINK_ADDRESS})"),
    arg("--timeout", type=float, default=60.0, metavar="S",
        help="to find the stack, and for the stream to start (default 60)"),
    arg("--keep", action="store_true", help="leave the files received in simdisk/Downloads"),
    _FORGET, _out_arg("bt-oppsend"), *_LOGGING,
])(oppsend_cmd)

command("bt-peer oppreceive", target=False, help="the simulator sends files to a virtual "
        "computer's object push server (OBEX)", args=[
    arg("--sim", type=Path, required=True, metavar="DIR",
        help="the simulator build directory to start (the files go into simdisk/"
        "arb-oppreceive, removed afterwards unless --keep)"),
    arg("--make", type=_size, action="append", metavar="SIZE",
        help="a file of SIZE random bytes to send (123, 300K, 5M; the same bytes each run, "
        "kept in OUT); may repeat, with --folder"),
    _PATTERN,
    arg("--folder", action="store_true",
        help="send the files' folder (the second file a folder down, the third two), "
        "not the one file"),
    arg("--squeeze", type=_size, default=0, metavar="N",
        help="the simulator holds N bytes of buflib from boot (less memory to send with)"),
    arg("--answer", choices=("yes", "no"), default="yes",
        help="the computer's answer to each file (no: Forbidden; default yes)"),
    arg("--max-packet", type=_bounded(255, 0xFFFF), default=0xFFFF, metavar="N",
        help="the largest OBEX packet the computer takes (255..65535; default 65535)"),
    arg("--connection-id", type=_bounded(0, 0xFFFFFFFF), metavar="N",
        help="the computer gives this ConnectionID; each request must carry it"),
    arg("--cancel-at", type=_size, metavar="N",
        help="the simulator cancels a file once N bytes of it went (an Abort must come)"),
    arg("--drop-at", type=_size, metavar="N",
        help="the computer loses the link once N bytes came (as out of range)"),
    arg("--refuse-at", type=_size, metavar="N",
        help="the computer refuses a file once N bytes of it came (Forbidden: the "
        "simulator says failed)"),
    _HCI, _STACK,
    arg("--acl-rate", type=int, default=1000, metavar="KBIT", help="air rate that paces "
        "the computer's and controller A's ACL packets (0: at once; default 1000)"),
    arg("--rx-frag", type=int, default=0, metavar="N",
        help="controller A gives the stack ACL data in pieces of at most N bytes (the "
        "YP3's driver: 512; default its buffer size)"),
    arg("--receiver-address", default=RECEIVER_ADDRESS,
        help=f"the computer's (default {RECEIVER_ADDRESS})"),
    arg("--receiver-sim", type=Path, metavar="DIR",
        help="a second simulator build directory (a copy of --sim's) receives, not the "
        "computer: simulator to simulator"),
    arg("--save-to", choices=("downloads", "sender"), default="downloads",
        help="the receiving simulator's Save Received Files To (default downloads)"),
    arg("--timeout", type=float, default=120.0, metavar="S",
        help="for the simulator's send to end (default 120)"),
    arg("--keep", action="store_true",
        help="leave the files in simdisk/arb-oppreceive (and the receiving simulator's "
        "Downloads)"),
    _FORGET, _out_arg("bt-oppreceive"), *_LOGGING,
])(oppreceive_cmd)

command("bt-peer hid", target={"yp3"}, needs={"shell"},
        help="this PC's adapter as a DualShock 4 or keyboard for the player", args=[
    *_HID_COMMON, _ADAPTER, _TARGET_ADDR,
    arg("--stay", type=float, default=0.0, metavar="S",
        help="stay connected S s more after the presses, polling the link and health"),
    arg("--play", metavar="FILE", help="the player plays FILE meanwhile"),
    arg("-v", "--verbose", action="store_true", help="Bumble's debug log too"),
])(hid_air_cmd)

command("bt-peer oppsend", target={"yp3"}, needs={"shell"},
        help="this PC sends files to the player over BlueZ's RFCOMM socket (object push)",
        args=[
    arg("file", nargs="*", type=Path, metavar="FILE", help="files to send, in order"),
    arg("--make", type=_size, action="append", metavar="SIZE",
        help="also send a file of SIZE random bytes (123, 300K, 5M); may repeat"),
    _PATTERN, _TARGET_ADDR,
    arg("--channel", type=int, default=2, metavar="N",
        help="the player's Object Push RFCOMM channel (default 2)"),
    arg("--answer", choices=("yes", "no", "none"), default="yes",
        help="the key pressed at each offer: yes (S) or no (L); none: no key, each "
        "offer times out to No (default yes)"),
    arg("--abort-at", type=_size, metavar="N",
        help="this PC aborts each file once it sent N bytes"),
    arg("--read-back", action="store_true",
        help="then boot the player as USB storage and check the files in /Downloads"),
    arg("--image", type=Path, metavar="ELF",
        help="with --read-back: the build to boot as USB storage (default the configured "
        "dev build)"),
    arg("--seconds", type=int, default=300, metavar="S",
        help="with --read-back: USB storage at most this long (default 300)"),
    arg("--keep", action="store_true", help="with --read-back: leave the files received"),
    arg("-v", "--verbose", action="store_true", help="debug log too"),
    _out_arg("bt-oppsend"),
])(oppsend_air_cmd)

_CHANNEL = arg("--channel", type=_bounded(1, 30), default=9, metavar="N",
               help="this PC's Object Push RFCOMM channel (1..30; default 9)")

command("bt-peer pcreceive", target=False, help="this PC's adapter takes files by object "
        "push (BlueZ, no obexd)", args=[
    arg("--answer", choices=("yes", "no"), default="yes",
        help="to each file (no: Forbidden at its offer; default yes)"),
    arg("--refuse-at", type=_size, metavar="N",
        help="refuse each file once N bytes of it came (Forbidden)"),
    _CHANNEL,
    arg("--seconds", type=float, default=0.0, metavar="S",
        help="then stop (default 0: at Ctrl-C)"),
    arg("-v", "--verbose", action="store_true", help="debug log too"),
    _out_arg("bt-pcreceive"),
])(pcreceive_cmd)

command("bt-peer oppreceive", target={"yp3"}, needs={"shell", "storage"},
        help="the player sends files to this PC's adapter (BlueZ); each case checked",
        args=[
    arg("case", nargs="*", choices=OPP_AIR_CASES, metavar="CASE",
        help=f"{' '.join(OPP_AIR_CASES)} (default: all, in this order)"),
    arg("--size", type=_size, default=300 << 10, metavar="SIZE",
        help="the one file's bytes (default 300K)"),
    arg("--big", type=_size, default=5 << 20, metavar="SIZE",
        help="the big file's (default 5M)"),
    arg("--at", type=_size, default=1 << 20, metavar="N",
        help="refuse and cancel: N bytes into the big file (default 1M)"),
    arg("--pattern", action="store_true",
        help="the files hold a counter (each 32-bit little-endian word is its offset), not "
        "random bytes: a damaged run tells where it came from"),
    arg("--to", metavar="ADDR",
        help="this PC's adapter (default: BlueZ's one powered adapter)"),
    _CHANNEL, _TARGET_ADDR,
    arg("--elf", type=Path,
        help="the dev build to boot, as USB storage and with its shell (default "
        "[targets.yp3] elf)"),
    arg("--seconds", type=int, default=900,
        help="its return time, should this run end without sending it back (default 900)"),
    arg("-v", "--verbose", action="store_true", help="debug log too"),
    _out_arg("bt-oppreceive-air"),
])(oppreceive_air_cmd)

command("bt-peer pcsink", target=False, help="this PC as the player's A2DP sink (BlueZ); "
        "analyse the stream", args=[
    arg("--seconds", type=int, default=30, help="to record (default 30)"),
    arg("--wait", type=int, default=600, metavar="S",
        help="for the player's stream to appear (default 600)"),
    arg("--name", default="Rockbox", help="trust devices whose name starts with this "
        "(default Rockbox)"),
    arg("--agent", default="NoInputNoOutput",
        help="the bluetoothctl agent's capability (default NoInputNoOutput)"),
    arg("--capture-sink", metavar="NAME",
        help="the null sink to make and record (default [bluetooth] capture_sink, "
        "arb_bt_capture)"),
    _out_arg("bt-pcsink"),
])(pcsink_cmd)

command("bt-peer pcheadset", target=False, help="this PC's adapter as a headset paging the "
        "player, cycle after cycle", args=[
    _ADAPTER, _ADDR,
    arg("--cycles", type=int, default=1),
    arg("--name", default="Test Headset", help="the headset's name (default Test Headset)"),
    arg("--switch-after", type=_range, default=(3.0, 3.0), metavar="S|A:B",
        help="ask for the peripheral role S s (or a time in A..B) after the page (default 3)"),
    arg("--switch-share", type=float, default=1.0,
        help="share of cycles that switch (default 1)"),
    arg("--no-switch", dest="switch_share", action="store_const", const=0.0,
        help="no cycle switches"),
    arg("--deadline", type=float, default=45.0, metavar="S",
        help="for every stage, from the page (default 45)"),
    arg("--min-packets", type=int, default=20,
        help="media packets that make the music play (default 20)"),
    arg("--play", type=float, default=5.0, metavar="S",
        help="media to receive once it plays (default 5)"),
    arg("--gap", type=float, default=5.0, metavar="S", help="between cycles (default 5)"),
    arg("--repage-wait", type=float, default=25.0, metavar="S",
        help="for the player's page after a lost link (default 25)"),
    arg("--lose-share", type=float, default=0.0,
        help="share of cycles whose link vanishes once the music plays"),
    arg("--relose-share", type=float, default=0.0,
        help="share of the player's re-pages that vanish before the stream"),
    arg("--seed", type=int, help="random seed (switch times, losses)"),
    _out_arg("bt-pcheadset"),
])(pcheadset_cmd)
