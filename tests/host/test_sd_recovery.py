"""sd-recovery's judge, on logs shaped like the YP3's (2026-12-17): a pass
per poke, its sdtests and the counter's peek."""

from __future__ import annotations

from auto_rockbox.suites.soak import sd_recovery_problems

ADDR = 0x008229F0
SDTEST_OK = "sdtest 256 KiB (16 KiB pieces) at 64 MHz: write 450 ms, read 560 ms, errors 0"
SDTEST_BAD = "sdtest 256 KiB (16 KiB pieces) at 64 MHz: write 450 ms, read 560 ms, errors -2"


def log(*passes: list[str]) -> str:
    out = ["boot: init done at tick 196"]
    for p in passes:
        out += ["sh: poke 008229f0 2", "poke 008229f0 = 00000002", *p]
    return "\n".join(out) + "\n"


def test_recovered() -> None:
    """Both passes recover with the counter used up: no problem"""
    ok = ["sd read lba 63040 n 1: rc -3 event 00000000 (try 1)", SDTEST_OK,
          "008229f0: 00000000"]
    assert sd_recovery_problems(log(ok, ok), ADDR, True) == []


def test_errors_or_unfired() -> None:
    """A recoverable fault that cost data, a counter left over, a pass with
    no sdtest result: each a problem; no poke at all is one too"""
    bad = [SDTEST_BAD, "008229f0: 00000000"]
    unfired = [SDTEST_OK, "008229f0: 00000001"]
    none = ["sh: sdtest: err", "008229f0: 00000000"]
    assert sd_recovery_problems(log(bad, unfired, none), ADDR, True) == [
        "pass 1: sdtest errors -2",
        "pass 2: 1 injected faults never fired",
        "pass 3: no sdtest result",
    ]
    assert sd_recovery_problems("boot: init done\n", ADDR, True) == \
        ["no fault injected (no poke in the log)"]


def test_unrecoverable() -> None:
    """Three faults: the request after them must work, the failed one may
    show errors or no result"""
    p = ["sh: sdtest: err", SDTEST_BAD, SDTEST_OK, "008229f0: 00000100"]
    assert sd_recovery_problems(log(p), ADDR, False) == []
    assert sd_recovery_problems(log([SDTEST_OK, SDTEST_BAD, "008229f0: 00000100"]), ADDR,
                                False) == ["pass 1: sdtest errors -2"]
