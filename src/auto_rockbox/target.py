"""What a player provides. A port subclasses `Target`, fills in the class
attributes and the transport methods, and registers it:

    @register_target
    class MyPlayer(Target):
        name = "myplayer"
        summary = "SoC, flash, how it is reached"
        lcd = Lcd(128, 160)
        key_letters = "UDLRS"
        capabilities = frozenset({"framebuffer"})

        def launch(self, req: RunRequest) -> None: ...
        def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool: ...
        def read_log(self) -> str: ...

The generic `run` (auto_rockbox.run) wraps these with the device lock, key
script checks, webcam frames and the framebuffer grab, so a port only writes
its transport.

Players of one chip family look alike on USB, so a target is pinned to its
player's USB port (`[targets.NAME] usb_port`): usb_device() opens only the
device there, refusing another chip's ROM by its iSerial (rom_serial), its
dev shell is the serial port there, and the device lock is then the port's
(auto_rockbox.usbport). While the FNB58 meter's lease names the player
(`arb fnb58 log --player NAME`), its port is the meter's ([fnb58] port).

Capabilities name optional features; commands that need one are only offered
to targets that declare it:
    framebuffer  read_framebuffer() works after a return
    shell        shell() gives a live dev shell (auto_rockbox.shell)
    battery      battery() reads the cell and guards the charger
    cold         RunRequest.cold boots through the normal boot chain
    usb          RunRequest.usb starts the dev shell on USB serial
    storage      mass_storage() puts the player's card on this PC
    mic          the dev shell's rec records a built-in mic
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from . import usbport
from .bt import bluez
from .elf import Elf
from .errors import ArbError
from .keys import SUFFIXES, KeyScriptError, check_script, duration_ms
from .lock import FAMILY_DIR, DeviceLock
from .workspace import Section, Workspace

if TYPE_CHECKING:
    import usb.core
    from PIL.Image import Image

    from .shell import Shell


class Unsupported(ArbError):
    """The target does not have this feature"""


class RunConfigError(ArbError):
    """A run's settings that its run config cannot carry"""


# The shared dev shell's run settings (apps/dev_shell.c) whose values are a
# closed set: any other value is ignored or taken as another. bluetooth=card
# overrides nothing (the card's setting stands, over a suite's own off); the
# dev config cannot turn the radio on: torture's bluetooth=on loads a .cfg
# (suites/rockbox_torture.py)
SETTING_VALUES: Mapping[str, tuple[str, ...]] = {
    "bluetooth": ("off", "card"), "usb": ("0", "1", "storage"),
    "poweroff": ("1", "dry", "real"), "crash": ("udf", "panic"), "sdlog": ("0", "1"),
}


def loaded_bytes(image: Path) -> bytes:
    """What IMAGE puts in the player's memory: an ELF's loaded segments
    (not its symbols or debug strings), any other image whole"""
    try:
        return b"".join(s.data for s in Elf(image).segments)
    except ValueError:              # not an ELF
        return image.read_bytes()


@dataclass(frozen=True)
class Lcd:
    width: int
    height: int
    format: str = "rgb565"          # or "rgb565-swapped": bytes swapped in memory


@dataclass
class RunRequest:
    image: Path                     # usually the build's rockbox.elf
    seconds: int                    # the image returns to the host after this long
    keys: str = ""                  # key script (auto_rockbox.keys)
    settings: dict[str, str] = field(default_factory=dict)   # --set k=v (apps/dev_shell.c)
    cold: bool = False
    usb: bool = False               # the dev shell on USB serial (run config usb=1)


@dataclass
class Battery:
    millivolts: int
    charging: bool
    note: str = ""


class Target(ABC):
    name: ClassVar[str]
    summary: ClassVar[str]
    lcd: ClassVar[Lcd]
    key_letters: ClassVar[str]      # letters the firmware's key-script parser takes
    key_suffixes: ClassVar[str] = SUFFIXES
    keys_max: ClassVar[int] = 255   # apps/dev_shell.c keys_script[256]
    # The dev build's USB product ID on Rockbox's vendor ID (the config's
    # USB_PRODUCT_ID): its card's disk and its dev shell are found by it
    usb_product: ClassVar[str | None] = None
    capabilities: ClassVar[frozenset[str]] = frozenset()
    return_margin: ClassVar[float] = 40.0   # seconds past req.seconds before "lost"
    # The log line a dev build writes when it returns on time: without it a
    # return was a hang, reset or power-off (suites/soak.py)
    return_line: ClassVar[str] = ""
    # A line (a regex) a dev build's log starts each boot with: soak's
    # --expect counts its lines per boot; "" = once per step
    boot_line: ClassVar[str] = ""
    # Log lines of this player's drivers that mean a failure, on top of
    # Rockbox's own (a regex)
    log_faults: ClassVar[str] = ""
    # The games every build must ship working (a plugin under the card's
    # .rockbox/rocks, e.g. games/pong.rock) with a key script that starts a
    # game from the plugin's own menu, plays it and quits the plugin with the
    # player's keys (suites/soak.py, games)
    games: ClassVar[dict[str, str]] = {}
    # The Clock app's key script (suites/soak.py, clock): from its dashboard
    # into each tool and the face, the stopwatch started and stopped, and out
    # of Clock with the player's keys; the same with the time unset
    clock_keys: ClassVar[str] = ""
    # The on-screen pad's key script (suites/soak.py, pad), Snake under it:
    # a game started from Snake's menu, the d-pad's arms down, left, up and
    # right, A twice and the power key tapped on the pad; Resume Game from
    # the menu that opens; out of Snake with the player's keys
    pad_keys: ClassVar[str] = ""
    # Run settings every soak boot gets unless --set or the step says otherwise
    soak_settings: ClassVar[dict[str, str]] = {}
    # The dev build's folder on the card (its DEV_CARD_DIR): the test tone
    # (tone.mp3) and the settings files the tests load
    dev_dir: ClassVar[str] = ""
    # The iSerial of the player's ROM (recovery) USB mode, which tells chip
    # families apart where their IDs do not (usbport); "" = not checked
    rom_serial: ClassVar[str] = ""
    # The lock file (in lock.FAMILY_DIR) that other tools for this chip family
    # flock exclusively before they touch any of its players (rockslop's
    # charger guard and flasher, yp3dev, ts17dev): a pinned target holds it
    # shared with its port's lock, so they keep off while arb runs on any
    # port; "" = none. TODO(cleanup): drop this hold once the rockslop in use
    # locks per port (auto-rockbox-usb-PORT.lock, only if the file exists,
    # non-blocking): until then its charger guard also skips the family's
    # idle players on other ports while an arb run holds one
    family_lock: ClassVar[str] = ""

    def __init__(self, ws: Workspace) -> None:
        self.ws = ws
        self.conf: Section = ws.target(self.name)

    def failsafe(self, image: Path) -> bool:
        """Whether IMAGE powers the player off after a hang or panic, as a
        release build must (release.failsafe), where a dev build returns to
        the host: the hang and panic steps then set the alarm that wakes it"""
        return False

    @property
    def usb_port(self) -> str | None:
        """The player's USB port now (sysfs name, e.g. "5-3.1.2"), the only
        one its tools talk to: config `usb_port`, or the meter's port while
        the meter's lease names this player (self.player, usbport.meter);
        None: unpinned"""
        m = usbport.meter(self.ws)
        if m and m.player == self.player:
            return m.port
        return self.conf.string("usb_port", "") or None

    @property
    def player(self) -> str:
        """This player's name on the bench: config `player`, default the
        target's name. Boards that share a target (the SL6801s, each in its own
        workspace) need their own, or one meter lease would move them all."""
        return self.conf.string("player", "") or self.name

    def usb_device(self, vid: int, pid: int) -> usb.core.Device:
        """The player's VID:PID device: the one on its port when pinned, and
        refused if its iSerial is not rom_serial (when set)"""
        port = self.usb_port
        p = usbport.find(vid, pid, port=port, serial=self.rom_serial or None)
        if p is None:
            where = f"on USB port {port}" if port else "connected"
            raise usbport.PortError(f"{vid:04x}:{pid:04x} is not {where}")
        return usbport.open(p)

    def lock(self) -> DeviceLock:
        """The device lock. Pinned (usb_port), one per USB port (usb-PORT), so
        players on different ports never wait for each other, and with it the
        family's lock file shared (family_lock). Unpinned, config `lock` names
        its file (in the temp dir), so that an older tool for the same player
        that flocks it is excluded; the family's file is not taken as well, as
        `lock` may name it (a second flock on it would wait for the first)."""
        if self.usb_port:
            return DeviceLock(f"usb-{self.usb_port}",
                              shared=FAMILY_DIR / self.family_lock if self.family_lock else None)
        return DeviceLock(self.name, file=self.conf.string("lock", "") or None)

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    def check_settings(self, image: Path, settings: Mapping[str, str]) -> None:
        """Refuses run SETTINGS (--set) that IMAGE would ignore, before any
        device call: a key it never reads (no such string in what it loads;
        a key that is the tail of another string slips through), or a value
        of a shared dev-shell setting it does not take (SETTING_VALUES)"""
        if not settings:
            return
        try:
            loaded = loaded_bytes(image)
        except OSError as e:
            raise RunConfigError(f"{image}: {e.strerror}") from None
        for k, v in settings.items():
            if k.encode() + b"\0" not in loaded:
                raise RunConfigError(f"--set {k}: {image.name} reads no such run setting")
            if (allowed := SETTING_VALUES.get(k)) and v not in allowed:
                raise RunConfigError(f"--set {k}={v}: {k} takes {'|'.join(allowed)}"
                                     + ("; torture takes bluetooth=on (a .cfg at each boot)"
                                        if k == "bluetooth" else ""))

    def check_keys(self, script: str) -> None:
        if len(script.encode()) > self.keys_max:
            raise KeyScriptError(f"key script over {self.keys_max} bytes")
        panel = (self.lcd.width, self.lcd.height) if self.has("touch") else None
        check_script(script, self.key_letters, self.key_suffixes, panel,
                     fingers=2 if self.has("touch2") else 1)

    def key_duration_ms(self, script: str) -> int:
        """How long the firmware takes over SCRIPT"""
        return duration_ms(script)

    @staticmethod
    def run_config(req: RunRequest) -> dict[str, str]:
        """The run config's lines for REQ (the dev build's dev_config()): the
        return time, the key script, usb=1 for the dev shell, then the
        settings; an explicit usb= setting beats req.usb"""
        if clash := {"return", "keys"} & req.settings.keys():
            raise RunConfigError(f"--set {'/'.join(sorted(clash))}: the return time is the "
                                 "run's SECONDS and the key script its --keys")
        cfg = {"return": str(req.seconds)}
        if req.keys:
            cfg["keys"] = req.keys
        if req.usb:
            cfg["usb"] = "1"
        return cfg | req.settings

    # The dev loop: put the image on the player and start it, with the run
    # config (return time, keys, settings) where the image will find it
    @abstractmethod
    def launch(self, req: RunRequest) -> None: ...

    # Until the image is back in the player's flashing mode or DEADLINE
    # (time.monotonic()) passes; TICK about every 0.2 s. True if it returned.
    @abstractmethod
    def wait_return(self, deadline: float, tick: Callable[[], None]) -> bool: ...

    # The dev log the last run left; ELF (the image that ran, if known) can
    # name the addresses in it
    @abstractmethod
    def read_log(self, elf: Path | None = None) -> str: ...

    # Optional around a run: charger guards, reading back state
    def before_run(self, req: RunRequest) -> None:
        return None

    def after_run(self, req: RunRequest, returned: bool) -> None:
        return None

    def run_done(self, req: RunRequest, returned: bool) -> None:
        """After the wait for a run's return, every way of running: the
        player's Bluetooth link to this PC cut, then after_run. A dev build
        that goes back by itself (its return time, a hang's watchdog) leaves
        the link to die on this side: one blocked this PC's shared adapter
        ~18 min (2026-12-16)"""
        self.drop_bt()
        self.after_run(req, returned)

    def drop_bt(self) -> bool:
        """The player's link to this PC ([targets.NAME] bt_address) cut from
        this PC, if BlueZ has one; whether it had"""
        addr = self.conf.get("bt_address")
        return bool(addr) and bluez.drop(addr)

    def read_framebuffer(self, elf: Path | None) -> Image:
        raise Unsupported(f"{self.name}: no framebuffer read")

    def shell(self) -> Shell:
        raise Unsupported(f"{self.name}: no dev shell")

    def battery(self) -> Battery:
        raise Unsupported(f"{self.name}: no battery read")

    # Boots IMAGE (default: the target's configured dev build) as USB mass
    # storage for up to SECONDS and yields the card's block device once this
    # PC sees it; on exit waits for the player to return. Takes the device
    # lock itself (auto_rockbox.card mounts and checks the device).
    def mass_storage(self, seconds: int,
                     image: Path | None = None) -> AbstractContextManager[Path]:
        raise Unsupported(f"{self.name}: no USB mass storage")
