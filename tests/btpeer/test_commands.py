"""`arb bt-peer`: the commands are registered (the over-the-air HID one for a
player with a shell), the workspace's [bluetooth] settings reach them, and
a missing Bumble or setting is an error before anything runs."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import tempfile
from pathlib import Path
from unittest import mock

from auto_rockbox import cli, registry
from auto_rockbox.btpeer import RADIO, RADIO_USE, BumbleMissing, adapter_lent, need_bumble
from auto_rockbox.btpeer.hidkeys import SimButtons
from auto_rockbox.commands import btpeer
from auto_rockbox.errors import UsageError
from auto_rockbox.lock import SharedLock, lease, leased_to
from auto_rockbox.registry import Context
from auto_rockbox.workspace import Workspace


def _workspace(toml: str = "") -> tuple[tempfile.TemporaryDirectory[str], Path]:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "auto-rockbox.toml").write_text(toml)
    return tmp, root


def test_registered() -> None:
    registry.load_plugins(Workspace(Path.cwd()))
    host = registry.host_commands()
    for action in ("sink", "hid", "sinkhid", "pcsink", "pcheadset"):
        assert f"bt-peer {action}" in host
    yp3 = registry.targets()["yp3"]
    air = registry.commands_for(yp3)["bt-peer hid"]
    assert air.fn is btpeer.hid_air_cmd and "shell" in air.needs


def test_settings_from_the_workspace() -> None:
    tmp, root = _workspace('[paths]\nbuild = "out"\n[bluetooth]\nsim_hci = "_:7000"\n'
                           "[bluetooth.sim_buttons]\nup = 16\npad_shift = 20\n")
    with tmp:
        ctx = Context(Workspace.find(root))
        assert btpeer._hci(ctx, None) == "_:7000"
        assert btpeer._hci(ctx, "127.0.0.1:1") == "127.0.0.1:1"
        assert btpeer._out(ctx, None, "bt-peer") == root / "out/bt-peer"
        assert btpeer._sim_buttons(ctx) == SimButtons(up=16, pad_shift=20)
    ctx = Context(Workspace(Path("/nonexistent")))
    assert btpeer._hci(ctx, None) == "127.0.0.1:6402"
    assert btpeer._sim_buttons(ctx) == SimButtons()


def _arb(root: Path, *argv: str) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = cli.main(["--workspace", str(root), *argv])
    return rc, err.getvalue()


def test_errors_before_anything_runs() -> None:
    tmp, root = _workspace()
    with tmp:
        with mock.patch("importlib.util.find_spec", return_value=None):
            try:
                need_bumble()
            except BumbleMissing as e:
                assert "uv sync --extra bt" in str(e)
            else:
                raise AssertionError("no BumbleMissing")
            rc, err = _arb(root, "bt-peer", "sink")
            assert rc == 1 and "uv sync --extra bt" in err
        rc, err = _arb(root, "bt-peer", "hid", "--kind", "keyboard", "--press", "up x")
        if "uv sync" not in err:                # with Bumble: the key is refused
            assert rc == 1 and "keyboard has no key x" in err, err
        rc, err = _arb(root, "bt-peer", "pcheadset")
        if "uv sync" not in err:                # with Bumble: no adapter configured
            assert rc == 2 and "[bluetooth] adapter" in err, err


def test_adapter_lent_only_when_free() -> None:
    """The commands that lend this PC's adapter to Bumble hold its lease and
    its use lock exclusive, neither waited for: they refuse while a torture
    run (or another command) has the lease, naming its player, or links
    through BlueZ (lock files in a temporary directory, not the bench's)"""
    tmp, root = _workspace('[bluetooth]\nadapter = "usb:10d7:b012"\n'
                           'player = "AA:BB:CC:DD:EE:FF"\n')
    with tmp, mock.patch.object(tempfile, "tempdir", str(root)):
        if importlib.util.find_spec("bumble") is not None:
            from auto_rockbox.btpeer import pcheadset  # noqa: PLC0415 (Bumble)
            with (lease(RADIO, player="yp3-s"),
                  mock.patch.object(pcheadset, "main", side_effect=AssertionError("lent"))):
                rc, err = _arb(root, "bt-peer", "pcheadset")
            assert rc == 1 and "this PC's adapter is leased to yp3-s (its torture or a bt-peer)" \
                in err, err
        try:
            with lease(RADIO), adapter_lent(None):
                raise AssertionError("lent while leased")
        except UsageError as e:
            assert str(e) == "this PC's adapter is leased to another run", e
        links = SharedLock(RADIO_USE)
        assert links.take(exclusive=False)          # a torture's bt-* links
        try:
            with adapter_lent("yp3"):
                raise AssertionError("lent under another run's links")
        except UsageError as e:
            assert "another run's links through BlueZ" in str(e), e
        assert leased_to(RADIO) is None             # let go again
        links.release()
        with adapter_lent("yp3"):
            assert leased_to(RADIO) == "yp3"
            assert not links.take(exclusive=False)  # exclusive meanwhile
        assert links.take(exclusive=True)
        links.release()
