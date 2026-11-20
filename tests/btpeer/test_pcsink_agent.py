"""pcsink's bluetoothctl agent against a stand-in bluetoothctl."""

from __future__ import annotations

import io
import sys
import tempfile
from pathlib import Path

from auto_rockbox.btpeer.pcsink import Agent

# bluetoothctl still connecting to bluetoothd: the agent registers only after
# default-agent was refused, as on 2026-11-20 (pairing then went to the
# desktop's agent and the TS28 gave up)
LATE_AGENT = """\
import sys
registered = False
for line in sys.stdin:
    cmd = line.strip()
    if cmd.startswith("agent "):
        print("Failed to register agent object", flush=True)
    elif cmd == "default-agent":
        print("Default agent request successful" if registered
              else "No agent is registered", flush=True)
    elif cmd.startswith("discoverable"):
        registered = True
        print("Agent registered", flush=True)
    elif cmd == "quit":
        break
"""


def test_default_agent_after_a_late_registration() -> None:
    said: list[str] = []
    log = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp) / "bluetoothctl.py"
        fake.write_text(LATE_AGENT)
        with Agent("Rockbox", "NoInputNoOutput", log, say=said.append,
                   argv=(sys.executable, "-I", str(fake))):
            pass
    assert "Default agent request successful" in log.getvalue()
    assert not any("not the default agent" in s for s in said), said
