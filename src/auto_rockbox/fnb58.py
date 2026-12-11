"""The FNIRSI FNB58 USB power meter, read over its own USB-C data port:
voltage, current, D+/D- and temperature, 100 samples a second.

The protocol is the one the open-source fnirsi-usb-power-data-logger speaks
(MIT; it also serves the FNB48S, 2e3c:0049). Every packet is 64 bytes: 0xAA, a
type byte, 61 bytes, then a CRC-8 (poly 0x39, init 0x42) over bytes 1..62.
Requests 0x81, 0x82, 0x82 start the stream and 0x83 once a second keeps it
going. A data packet (type 0x04) holds 4 samples of 15 bytes from byte 2:
voltage and current as u32 LE in 10 uV and 10 uA, D+ and D- as u16 in mV, one
byte of unknown meaning, temperature as u16 in 0.1 C.

The meter sends no sequence numbers, energy or charge: time is counted in
samples (10 ms each) and the charge and energy are integrated here. A lost
packet shows only as host time running ahead of sample time; the summary
reports both.
"""

from __future__ import annotations

import contextlib
import csv
import json
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, TextIO

import usb.core
import usb.util

from .errors import ArbError

VID = 0x2E3C
MODELS = {0x5558: "FNB58", 0x0049: "FNB48S"}
PACKET = 64
SAMPLE_S = 0.01                 # the meter's sample period
SAMPLES_PER_PACKET = 4
DATA = 0x04                     # packet type of a data packet
START = (0x81, 0x82, 0x82)      # requests that start the stream
KEEPALIVE = 0x83                # request that keeps it going
KEEPALIVE_S = 1.0
READ_TIMEOUT_MS = 5000
DRAIN_IDLE_MS = 1000            # the reference logger's drain timeout
DRAIN_MAX_S = 30.0
MAX_REOPENS = 3


class MeterError(ArbError):
    pass


def crc8(data: bytes) -> int:
    """CRC-8, poly 0x39, init 0x42, no reflection or final xor (check 0x4b)"""
    crc = 0x42
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x39) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def request(code: int) -> bytes:
    """The 64-byte request packet CODE"""
    body = bytes([code]) + bytes(PACKET - 3)
    return b"\xaa" + body + bytes([crc8(body)])


@dataclass(frozen=True)
class Sample:
    volts: float
    amps: float
    dp: float                   # D+ (V)
    dn: float                   # D- (V)
    temp_c: float


def decode(packet: bytes) -> list[Sample] | None:
    """The 4 samples of a data packet; None for another packet type. A data
    packet whose CRC fails raises MeterError."""
    if len(packet) != PACKET or packet[0] != 0xAA:
        raise MeterError(f"not a meter packet: {packet[:4].hex()}... ({len(packet)} bytes)")
    if packet[1] != DATA:
        return None
    if crc8(packet[1:-1]) != packet[-1]:
        raise MeterError("data packet CRC mismatch")
    out = []
    for i in range(SAMPLES_PER_PACKET):
        o = 2 + 15 * i
        u32 = lambda at: int.from_bytes(packet[at:at + 4], "little")   # noqa: E731
        u16 = lambda at: int.from_bytes(packet[at:at + 2], "little")   # noqa: E731
        out.append(Sample(u32(o) / 1e5, u32(o + 4) / 1e5, u16(o + 8) / 1e3,
                          u16(o + 10) / 1e3, u16(o + 13) / 10))
    return out


def find(wait_s: float = 0.0, not_at: tuple[int, int] | None = None) -> Any:
    """The meter on USB, waiting up to WAIT_S for one (at another USB address
    than NOT_AT, i.e. one that was replugged). Reads the bus listing only,
    never the device."""
    deadline = time.monotonic() + wait_s
    while True:
        dev = usb.core.find(idVendor=VID, custom_match=lambda d: d.idProduct in MODELS)
        if dev is not None and (dev.bus, dev.address) != not_at:
            return dev
        if time.monotonic() >= deadline:
            return None
        time.sleep(1.0)


def address() -> tuple[int, int] | None:
    """(bus, address) of the meter now, or None"""
    dev = find()
    return None if dev is None else (dev.bus, dev.address)


class Meter:
    """The FNB58 on USB: `samples()` streams until the caller stops. Opening
    and closing follow the reference logger exactly: a bus reset (the meter's
    power path doesn't notice), the kernel's drivers detached, the start
    requests; on close, reads until the stream has really stopped. Leaving
    the meter streaming with no one reading freezes it, display and all.

    This meter's stream won't restart once it has stopped, so a meter is
    opened once per power-up: NOT_AT (the address it had) waits for it to
    come back power-cycled, at a new address. With REOPEN_S, a meter that
    drops off the bus and comes back within REOPEN_S is reopened, at most
    MAX_REOPENS times. A meter that goes silent but stays on the bus is
    frozen: it is left alone and samples() ends."""

    def __init__(self, wait_s: float = 0.0, reopen_s: float = 0.0,
                 not_at: tuple[int, int] | None = None) -> None:
        self.wait_s = wait_s
        self.reopen_s = reopen_s
        self.not_at = not_at            # open only a meter at another USB address
        self.dev: Any = None
        self.address = (0, 0)
        self.model = ""
        self.crc_errors = 0
        self.reopens = 0

    def __enter__(self) -> Meter:
        self._open(self.wait_s)
        return self

    def __exit__(self, et: type[BaseException] | None, ev: BaseException | None,
                 tb: TracebackType | None) -> None:
        if self.dev is not None:
            self._drain()
        self._release()

    def _drain(self) -> None:
        """Reads until the meter has sent nothing for DRAIN_IDLE_MS (its stream
        stops once the keep-alives do), at most DRAIN_MAX_S"""
        end = time.monotonic() + DRAIN_MAX_S
        with contextlib.suppress(usb.core.USBError):    # the timeout ends it
            while time.monotonic() < end:
                self.ep_in.read(PACKET, timeout=DRAIN_IDLE_MS)

    def _open(self, wait_s: float) -> None:
        dev = find(wait_s, self.not_at)
        if dev is None:
            raise MeterError(
                f"the FNB58 did not come back at a new USB address within {wait_s:g} s"
                if self.not_at else
                f"no FNB58 ({VID:04x}:{next(iter(MODELS)):04x}) on USB"
                + (f" for {wait_s:g} s" if wait_s else "")
                + ": is its own USB-C data port connected to this PC?")
        self.dev, self.model = dev, MODELS[dev.idProduct]
        self.address = (dev.bus, dev.address)
        try:
            dev.reset()
            hid = [i.bInterfaceNumber for c in dev for i in c if i.bInterfaceClass == 0x03]
            if not hid:
                raise MeterError(f"the {self.model} has no HID interface")
            for n in {i.bInterfaceNumber for c in dev for i in c}:
                if dev.is_kernel_driver_active(n):
                    dev.detach_kernel_driver(n)
            dev.set_configuration()
            intf = dev.get_active_configuration()[(hid[0], 0)]
            direction = usb.util.endpoint_direction
            self.ep_out = usb.util.find_descriptor(
                intf, custom_match=lambda e: direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
            self.ep_in = usb.util.find_descriptor(
                intf, custom_match=lambda e: direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN)
            if self.ep_out is None or self.ep_in is None:
                raise MeterError(f"the {self.model}'s HID interface lacks an IN or OUT endpoint")
        except usb.core.USBError as e:
            self._release()
            raise MeterError(f"{self.model}: {e} (no access? install tools/udev/70-fnb58.rules)"
                             ) from e
        except MeterError:
            self._release()
            raise

    def _release(self) -> None:
        if self.dev is not None:
            usb.util.dispose_resources(self.dev)
            self.dev = None

    def samples(self) -> Iterator[Sample]:
        while True:
            try:
                yield from self._stream()
            except MeterError as e:
                if not self.reopen_s or self.reopens >= MAX_REOPENS:
                    raise
                self.not_at = self.address
                self._release()
                try:
                    self._open(self.reopen_s)
                except MeterError as gone:
                    raise MeterError(f"{e}; {gone} (frozen? replug it)") from e
                self.reopens += 1

    def _stream(self) -> Iterator[Sample]:
        try:
            for code in START:
                self.ep_out.write(request(code))
            keepalive = time.monotonic() + KEEPALIVE_S
            while True:
                packet = bytes(self.ep_in.read(PACKET, timeout=READ_TIMEOUT_MS))
                if time.monotonic() >= keepalive:
                    self.ep_out.write(request(KEEPALIVE))
                    keepalive = time.monotonic() + KEEPALIVE_S
                try:
                    got = decode(packet)
                except MeterError:
                    self.crc_errors += 1
                    continue
                yield from got or ()
        except usb.core.USBTimeoutError as e:
            raise MeterError(f"the {self.model} sent nothing for {READ_TIMEOUT_MS} ms") from e
        except usb.core.USBError as e:
            raise MeterError(f"the {self.model}: {e}") from e


# ---------------------------------------------------------------- logging

ROW_FIELDS = ("utc", "t_s", "volts", "ma", "mw", "ma_min", "ma_max", "dp_v", "dn_v",
              "temp_c", "mah", "mwh")
RAW_FIELDS = ("t_s", "volts", "ma", "dp_v", "dn_v", "temp_c")


@dataclass
class Summary:
    model: str = ""
    start_utc: str = ""
    samples: int = 0
    meter_s: float = 0.0        # samples x 10 ms
    host_s: float = 0.0         # wall time: well over meter_s means lost packets
    mean_ma: float = 0.0
    mean_mw: float = 0.0
    mah: float = 0.0
    mwh: float = 0.0
    crc_errors: int = 0
    reopens: int = 0            # times the meter was lost and reopened
    stopped: str = ""

    def line(self) -> str:
        return (f"{self.meter_s:.0f} s ({self.samples} samples, host {self.host_s:.0f} s): "
                f"mean {self.mean_ma:.2f} mA {self.mean_mw:.1f} mW; {self.mah:.3f} mAh "
                f"{self.mwh:.2f} mWh; {self.crc_errors} bad packets, {self.reopens} reopens; "
                f"{self.stopped}")


@dataclass
class _Interval:
    n: int = 0
    volts: float = 0.0
    ma: float = 0.0
    mw: float = 0.0
    ma_min: float = float("inf")
    ma_max: float = float("-inf")
    last: Sample | None = field(default=None)

    def add(self, s: Sample) -> None:
        ma = s.amps * 1e3
        self.n += 1
        self.volts += s.volts
        self.ma += ma
        self.mw += s.volts * ma
        self.ma_min = min(self.ma_min, ma)
        self.ma_max = max(self.ma_max, ma)
        self.last = s


def record(samples: Iterable[Sample], out: TextIO, *, every_s: float = 1.0,
           seconds: float | None = None, stop_at: float | None = None, raw: bool = False,
           progress: Callable[[str], None] | None = None, progress_s: float = 60.0,
           clock: Callable[[], float] = time.monotonic,
           now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Summary:
    """Writes SAMPLES to OUT as CSV: a row every EVERY_S of sample time (means,
    current range, running mAh/mWh), or with RAW one row per sample. Stops after
    SECONDS of sample time, when CLOCK reaches STOP_AT (checked once a second
    of samples), at the end of SAMPLES, on KeyboardInterrupt or on
    a MeterError (the meter unplugged), whose text ends up in `stopped`.
    PROGRESS gets a status line every PROGRESS_S."""
    w = csv.writer(out)
    w.writerow(RAW_FIELDS if raw else ROW_FIELDS)
    per_row = max(1, round(every_s / SAMPLE_S))
    per_progress = max(1, round(progress_s / SAMPLE_S))
    limit = None if seconds is None else round(seconds / SAMPLE_S)
    s = Summary(start_utc=now().isoformat(timespec="milliseconds"), stopped="end of stream")
    t0 = clock()
    row = _Interval()
    ma_sum = mw_sum = 0.0
    try:
        for x in samples:
            s.samples += 1
            ma, mw = x.amps * 1e3, x.volts * x.amps * 1e3
            ma_sum += ma
            mw_sum += mw
            s.mah += ma * SAMPLE_S / 3600
            s.mwh += mw * SAMPLE_S / 3600
            t = s.samples * SAMPLE_S
            if raw:
                w.writerow((f"{t:.2f}", f"{x.volts:.5f}", f"{ma:.2f}", f"{x.dp:.3f}",
                            f"{x.dn:.3f}", f"{x.temp_c:.1f}"))
            else:
                row.add(x)
                if row.n == per_row:
                    _write_row(w, row, t, s, now())
                    out.flush()
                    row = _Interval()
            if progress and s.samples % per_progress == 0:
                progress(f"{t:.0f} s: {x.volts:.3f} V {ma:.1f} mA; "
                         f"mean {ma_sum / s.samples:.2f} mA, {s.mah:.3f} mAh")
            if limit is not None and s.samples >= limit:
                s.stopped = f"{seconds:g} s logged"
                break
            if stop_at is not None and s.samples % 100 == 0 and clock() >= stop_at:
                s.stopped = "stop time reached"
                break
    except KeyboardInterrupt:
        s.stopped = "interrupted"
    except MeterError as e:
        s.stopped = str(e)
    if row.n and not raw:
        _write_row(w, row, s.samples * SAMPLE_S, s, now())
    out.flush()
    s.meter_s = round(s.samples * SAMPLE_S, 2)
    s.host_s = round(clock() - t0, 2)
    if s.samples:
        s.mean_ma = round(ma_sum / s.samples, 3)
        s.mean_mw = round(mw_sum / s.samples, 2)
    s.mah, s.mwh = round(s.mah, 4), round(s.mwh, 3)
    return s


def _write_row(w: Any, row: _Interval, t: float, s: Summary, stamp: datetime) -> None:
    assert row.last is not None
    w.writerow((stamp.isoformat(timespec="milliseconds"), f"{t:.2f}",
                f"{row.volts / row.n:.5f}", f"{row.ma / row.n:.3f}", f"{row.mw / row.n:.2f}",
                f"{row.ma_min:.2f}", f"{row.ma_max:.2f}", f"{row.last.dp:.3f}",
                f"{row.last.dn:.3f}", f"{row.last.temp_c:.1f}", f"{s.mah:.4f}",
                f"{s.mwh:.3f}"))


def write_summary(path: Path, s: Summary) -> None:
    path.write_text(json.dumps(asdict(s), indent=2) + "\n")
