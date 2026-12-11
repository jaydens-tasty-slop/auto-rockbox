"""A bt-* step's HCI trace with a stand-in btmon: kept when the step failed
or raised, removed when it passed, a btmon that refuses reported once."""

from __future__ import annotations

import tempfile
from pathlib import Path

from auto_rockbox.bt import hcitrace


def fake_btmon(root: Path, body: str) -> str:
    p = root / "btmon"
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(0o755)
    return str(p)


def test_trace() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        btmon = fake_btmon(root, 'echo snoop > "$2"; exec sleep 30')
        for failed in (True, False):
            path = root / f"001-bt-rate-{failed}-hci.btsnoop"
            with hcitrace.trace(btmon, path, keep=lambda f=failed: f) as hci:
                assert hci.path == path and not hci.error
                assert path.read_text() == "snoop\n"
            assert path.exists() == failed
        path = root / "002-bt-onoff-hci.btsnoop"
        try:
            with hcitrace.trace(btmon, path, keep=lambda: False):
                raise TimeoutError("player lost")
        except TimeoutError:
            pass
        assert path.exists()                # a step that raised keeps it


def test_no_trace() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "001-bt-rate-hci.btsnoop"
        with hcitrace.trace("", path, keep=lambda: True) as hci:
            assert hci.path is None and not hci.error
        refusing = fake_btmon(root, 'echo "Failed to open channel" >&2; exit 1')
        with hcitrace.trace(refusing, path, keep=lambda: True) as hci:
            assert hci.path is None and "exited 1: Failed to open channel" in hci.error
        with hcitrace.trace(str(root / "nosuch"), path, keep=lambda: True) as hci:
            assert hci.path is None and "No such file" in hci.error
        assert not path.exists()
