"""What each peer is asked to do: its options, with the defaults the
commands show, and the timed steps of a sink run. No Bumble here, so the
commands can build these without the extra."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import UsageError
from .hidkeys import SimButtons

HCI = "127.0.0.1:6402"                  # where the simulator looks for its controller
STACK_ADDRESS = "F0:F0:F0:F0:F0:01"     # virtual controller A (the stack under test)
SINK_ADDRESS = "F0:F0:F0:F0:F0:02"
HID_ADDRESS = "F0:F0:F0:F0:F0:03"
OPP_ADDRESS = "F0:F0:F0:F0:F0:04"
RECEIVER_ADDRESS = "F0:F0:F0:F0:F0:05"

# AVRCP passthrough keys of a sink run's --keys
AVRCP_KEYS = ("play", "pause", "stop", "next", "previous", "volup", "voldown", "ffwd",
              "rewind")
_VALUED = {"vol": 127, "batt": 100, "rate": None, "nodiscover": None, "noopen": None}


def split_hci(spec: str) -> tuple[str | None, int]:
    """HOST:PORT as the virtual controller's server listens on it (HOST "_":
    every interface)"""
    host, _, port = spec.rpartition(":")
    if not host or not port.isdigit():
        raise UsageError(f"{spec!r}: HOST:PORT for the HCI server")
    return (None if host == "_" else host), int(port)


@dataclass(frozen=True)
class StackSettings:
    """Controller A, the one the stack under test drives"""

    address: str = STACK_ADDRESS
    acl_size: int = 1021            # ACL buffer size (Read_Buffer_Size)
    acl_count: int = 8              # ACL buffers
    acl_rate: int = 1000            # air kbit/s that frees them; 0: at once
    eir: bool = True                # False: refuses Write_Inquiry_Mode(2)
    rx_frag: int = 0                # ACL to the stack in pieces of at most this
                                    # (the YP3's driver: 512); 0: acl_size
    rx_fuzz: int | None = None      # seed: each PDU to the stack cut at up to
                                    # two random points instead


@dataclass(frozen=True)
class Step:
    """A timed action in a sink run, T s after the stream first starts:
    an AVRCP key press, or (with a value) vol=, batt=, rate=, nodiscover=,
    noopen=, or lose"""

    t: float
    action: str
    value: int | None = None

    def __str__(self) -> str:
        return self.action if self.value is None else f"{self.action}={self.value}"


def parse_steps(text: str) -> list[Step]:
    """ "5:pause 7:play 9:vol=40 12:lose" (spaces or commas between)"""
    steps = []
    for token in re.split(r"[\s,]+", text.strip()):
        if not token:
            continue
        t, _, what = token.lower().partition(":")
        try:
            at = float(t)
        except ValueError:
            raise UsageError(f"{token!r}: T:KEY, T seconds after the stream starts") from None
        name, eq, value = what.partition("=")
        if eq and name in _VALUED and value.isdigit():
            top = _VALUED[name]
            if top is not None and int(value) > top:
                raise UsageError(f"{token!r}: {name} is at most {top}")
            steps.append(Step(at, name, int(value)))
        elif not eq and (what == "lose" or what in AVRCP_KEYS):
            steps.append(Step(at, what))
        else:
            raise UsageError(f"unknown key {what!r} (use {', '.join(AVRCP_KEYS)}, vol=N, "
                             "batt=N, rate=KBIT, nodiscover=N, noopen=N, lose)")
    return steps


@dataclass
class SinkOptions:
    """bt-peer sink: the virtual A2DP sink + AVRCP controller (+ HFP unit)"""

    out: Path
    hci: str = HCI
    stack: StackSettings = field(default_factory=StackSettings)
    sink_address: str = SINK_ADDRESS
    mtu: int = 672                  # the sink's L2CAP MTU for AVDTP channels
    connect: bool = False           # the sink pages the stack
    computer: bool = False          # a computer's class of device (a PC as sink)
    connect_delay: float = 3.0
    connect_timeout: float = 60.0
    sink_central: bool = False      # accept the stack's page as central (BlueZ does)
    sink_no_switch: bool = False    # page the stack without allowing a role switch
    configure: bool = False         # with connect: the sink configures and opens
    keys: list[Step] = field(default_factory=list)
    abs_volume: int | None = None   # AVRCP absolute volume, starting here (0..127)
    suspend: float | None = None    # SUSPEND this long after the stream starts
    disconnect: float | None = None
    hf: int | None = None           # an HFP hands-free unit too, battery at this %
    hf_apple: bool = False
    hf_connect: bool = False
    drop_discover: int = 0
    drop_avdtp_open: int = 0
    drop_avrcp: int = 0
    avrcp_query: bool = False
    seconds: float = 60.0           # audio to receive before the report
    expect_freq: float = 1000.0
    exit_after: bool = True
    sdp: bool = False
    allow_unencrypted: bool = False
    forget: bool = False
    verbose: bool = False
    trace: bool = False


@dataclass
class OppAirOptions:
    """bt-peer oppsend on a player: this PC sends files to it through BlueZ's
    RFCOMM socket, each offer answered by a key on the player's dev shell"""

    out: Path
    player: str                     # the player's BD_ADDR
    files: list[Path] = field(default_factory=list)
    make: list[int] = field(default_factory=list)   # sizes of random files to send too
    pattern: bool = False           # ...counter-pattern files instead (pattern_bytes())
    channel: int = 2                # the player's Object Push RFCOMM channel (sdp.c)
    answer: str = "yes"             # the key pressed at each offer: yes (S), no (L), none
    abort_at: int | None = None     # the PC aborts each file this far in
    keep: bool = False              # with a card mount: leave the files received
    verbose: bool = False


@dataclass
class HidOptions:
    """bt-peer hid: a DualShock 4 or keyboard against the stack, virtual
    (against the simulator) or over the air (this PC's adapter)"""

    out: Path
    kind: str = "ds4"
    press: list[str] = field(default_factory=list)
    connect: bool = False           # the device pages the stack, as a paired one does
    connect_delay: float = 5.0
    step: float = 1.0
    hold: float = 0.15              # under the 0.3 s key repeat: one menu step a press
    rate: float | None = None       # DS4 reports/s until told (None: 1000; keyboard 0)
    refuse_boot: bool = False
    legacy: bool = False
    type_delay: float = 0.0
    just_works: bool = False
    silent: bool = False
    unplug: bool = False
    timeout: float = 40.0           # for the HID channels to come up
    forget: bool = False
    verbose: bool = False
    trace: bool = False
    # virtual
    hci: str = HCI
    stack: StackSettings = field(default_factory=StackSettings)
    device_address: str = HID_ADDRESS
    sim: Path | None = None         # a simulator build directory to start
    shots: bool = False
    buttons: SimButtons = field(default_factory=SimButtons)
    # over the air
    stay: float = 0.0
    play: str | None = None

    @property
    def reports_per_s(self) -> float:
        if self.rate is not None:
            return self.rate
        return 1000.0 if self.kind == "ds4" else 0.0


@dataclass
class SinkHidOptions:
    """bt-peer sinkhid: the virtual sink and a virtual input device connected
    to the stack at once (multipoint), the simulator started here"""

    out: Path
    sim: Path                       # the simulator build directory
    hci: str = HCI
    stack: StackSettings = field(default_factory=StackSettings)
    sink_address: str = SINK_ADDRESS
    device_address: str = HID_ADDRESS
    kind: str = "ds4"
    press: list[str] = field(default_factory=lambda: ["up", "down", "up", "down"])
    step: float = 1.0
    hold: float = 0.15
    pad_at: float = 8.0             # s after the simulator's scan: it connects the device
    drop_at: float = 20.0           # ...disconnects it
    back_at: float = 24.0           # ...connects it again (not with pad_pages)
    relink_at: float = 44.0         # ...and again after its loss
    pad_pages: bool = False         # the device pages the stack to come back
    timeout: float = 30.0           # for each phase
    expect_freq: float = 1000.0
    forget: bool = False
    verbose: bool = False
    trace: bool = False
    buttons: SimButtons = field(default_factory=SimButtons)


@dataclass
class OppOptions:
    """bt-peer oppsend: a virtual phone sending files to the stack's object
    push server, the simulator started here; with sink beside a stream"""

    out: Path
    sim: Path                       # the simulator build directory
    files: list[Path] = field(default_factory=list)
    make: list[int] = field(default_factory=list)   # sizes of random files to send too
    pattern: bool = False           # ...counter-pattern files instead (pattern_bytes())
    squeeze: int = 0                # buflib bytes the simulator holds from boot
    hci: str = HCI
    stack: StackSettings = field(default_factory=StackSettings)
    sender_address: str = OPP_ADDRESS
    answer: str = "yes"             # the simulator's answer to each offer: yes, no, none
    press_once: int | None = None   # s: one press of it this long after each offer
    backlight: int | None = None    # s: the simulator's backlight timeout (a dark screen)
    cancel_at: int | None = None    # the simulator cancels each file this far in
    abort_at: int | None = None     # the phone aborts each file this far in
    shutdown_at: int | None = None  # the simulator shuts down this far into a file
    reconnect_at: int | None = None  # the phone connects again this far into the first
    sniff: int = 0                  # slots: the phone asks for sniff mode with this
                                    # interval around and within each file (0: not)
    auto_accept: bool = False       # the simulator takes paired senders' files unasked
    relink: bool = False            # each file on a link of its own (paged anew)
    frame_size: int = 1000          # the RFCOMM N1 the phone asks for
    discoverable: float = 120.0     # s: how long the simulator makes the stack so
    sink: bool = False              # files beside the virtual sink's stream
    sink_address: str = SINK_ADDRESS
    expect_freq: float = 1000.0
    timeout: float = 60.0           # to find the stack, for the stream to start
    keep: bool = False              # leave the files received in simdisk/Downloads
    forget: bool = False
    verbose: bool = False
    trace: bool = False


@dataclass
class OppReceiveOptions:
    """bt-peer oppreceive: the simulator sends files to a virtual computer's
    object push server, the simulator started here"""

    out: Path
    sim: Path                       # the simulator build directory
    make: list[int] = field(default_factory=list)   # sizes of the files to send
    pattern: bool = False           # counter-pattern files (pattern_bytes()), not random
    folder: bool = False            # sent as their folder, else the one file
    squeeze: int = 0                # buflib bytes the simulator holds from boot
    hci: str = HCI
    stack: StackSettings = field(default_factory=StackSettings)
    receiver_address: str = RECEIVER_ADDRESS
    answer: str = "yes"             # the computer's answer to each file: yes, no
    max_packet: int = 0xFFFF        # the largest OBEX packet it takes
    connection_id: int | None = None    # given in its Connect response: each request
                                        # must carry it
    cancel_at: int | None = None    # the simulator cancels a file this far in
    drop_at: int | None = None      # the link is lost once this many body bytes are in
    refuse_at: int | None = None    # the computer refuses a file once this many bytes came
    timeout: float = 120.0          # s: for the simulator's send to end
    keep: bool = False              # leave the files in simdisk
    forget: bool = False
    verbose: bool = False
    trace: bool = False
    receiver_sim: Path | None = None    # a second simulator receives, not the computer
    save_to: str = "downloads"      # ...its Save Received Files To: downloads, sender


@dataclass
class PcReceiveOptions:
    """bt-peer pcreceive: this PC's adapter takes files by object push,
    through BlueZ (no obexd)"""

    out: Path
    channel: int = 9                # its Object Push RFCOMM channel
    answer: str = "yes"             # to each file: yes, no
    refuse_at: int | None = None    # Forbidden once this many bytes of a file came
    seconds: float = 0.0            # then it ends (0: at Ctrl-C)
    verbose: bool = False


# bt-peer oppreceive on a player: its cases, in the order they run
OPP_AIR_CASES = ("one", "big", "folder", "decline", "refuse", "cancel")


@dataclass
class OppReceiveAirOptions:
    """bt-peer oppreceive on a player: it sends files to this PC's adapter
    (pcreceive's receiver), started on its dev shell"""

    out: Path
    player: str                     # its BD_ADDR: the connections must come from it
    cases: list[str] = field(default_factory=list)
    size: int = 300 << 10           # the one file's bytes
    big: int = 5 << 20              # the big file's
    at: int = 1 << 20               # refuse and cancel: this far into the big file
    pattern: bool = False           # counter-pattern files (pattern_bytes()), not random
    to: str | None = None           # this PC's adapter (default: BlueZ's one powered)
    channel: int = 9
    verbose: bool = False


@dataclass
class HeadsetOptions:
    """bt-peer pcheadset: this PC's adapter as a headset paging the player"""

    out: Path
    adapter: str                    # Bumble transport, e.g. usb:VID:PID
    player: str                     # its BD_ADDR
    name: str = "Test Headset"
    cycles: int = 1
    switch_after: tuple[float, float] = (3.0, 3.0)
    switch_share: float = 1.0
    deadline: float = 45.0
    min_packets: int = 20
    play: float = 5.0
    gap: float = 5.0
    repage_wait: float = 25.0
    lose_share: float = 0.0
    relose_share: float = 0.0
    seed: int | None = None


@dataclass
class PcSinkOptions:
    """bt-peer pcsink: this PC as the player's A2DP sink through BlueZ"""

    out: Path
    seconds: int = 30
    wait: int = 600
    name: str = "Rockbox"           # the player's name starts with this
    agent: str = "NoInputNoOutput"
    capture_sink: str = "arb_bt_capture"
