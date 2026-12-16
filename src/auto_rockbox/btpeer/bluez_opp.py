"""This PC's object push server profile in BlueZ, for bt-peer pcreceive
(pcreceive.py), which runs this file with the system's Python: it needs
dbus-python and PyGObject, which arb's own Python has not. No obexd.

It registers an Object Push profile with org.bluez.ProfileManager1 (server
role, RFCOMM channel CHANNEL, no authentication or authorization asked,
never connecting out; BlueZ adds its SDP record) and hands each connection
BlueZ makes to arb with its socket. arb hears from it over LINK, an
inherited SOCK_SEQPACKET socket, one message a packet:

    adapter PATH ADDRESS POWERED    each adapter BlueZ has (POWERED 0 or 1)
    registered PATH CHANNEL         the profile is up at object PATH
    connection DEVICE               a connection; its socket comes with it
    disconnect DEVICE               BlueZ asks that it end
    released                        BlueZ dropped the profile
    error TEXT                      registering failed (then it exits 1)

It unregisters the profile and exits once LINK closes (arb is done, or
gone), on SIGINT or SIGTERM, or when BlueZ releases it.

    python3 -I bluez_opp.py LINK_FD CHANNEL
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import sys
from typing import Any

import dbus  # ty: ignore[unresolved-import]
import dbus.service  # ty: ignore[unresolved-import]
from dbus.mainloop.glib import DBusGMainLoop  # ty: ignore[unresolved-import]
from gi.repository import GLib  # ty: ignore[unresolved-import]

BLUEZ = "org.bluez"
PROFILE = "org.bluez.Profile1"
OPP_UUID = "00001105-0000-1000-8000-00805f9b34fb"


def tell(link: socket.socket, text: str, fds: list[int] | None = None) -> None:
    socket.send_fds(link, [text.encode()], fds or [])


class Profile(dbus.service.Object):
    """The object BlueZ calls (org.bluez.Profile1)"""

    def __init__(self, bus: Any, path: str, link: socket.socket, loop: Any) -> None:
        super().__init__(bus, path)
        self.link = link
        self.loop = loop

    @dbus.service.method(PROFILE, in_signature="", out_signature="")
    def Release(self) -> None:
        tell(self.link, "released")
        self.loop.quit()

    @dbus.service.method(PROFILE, in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device: str, fd: Any, _props: Any) -> None:
        own = fd.take()
        try:
            tell(self.link, f"connection {device}", [own])
        finally:
            os.close(own)

    @dbus.service.method(PROFILE, in_signature="o", out_signature="")
    def RequestDisconnection(self, device: str) -> None:
        tell(self.link, f"disconnect {device}")


def adapters(bus: Any) -> list[str]:
    """Each adapter's line: its object path, address and whether powered"""
    root = bus.get_object(BLUEZ, "/")
    objects = root.GetManagedObjects(dbus_interface="org.freedesktop.DBus.ObjectManager")
    return [f"adapter {path} {a['Address']} {int(bool(a['Powered']))}"
            for path, ifaces in sorted(objects.items())
            if (a := ifaces.get("org.bluez.Adapter1")) is not None]


def serve(bus: Any, link: socket.socket, channel: int) -> int:
    """Registers, serves until told to stop, unregisters"""
    loop = GLib.MainLoop()
    path = f"/org/rockbox/arb/opp{os.getpid()}"
    Profile(bus, path, link, loop)
    for line in adapters(bus):
        tell(link, line)
    manager = dbus.Interface(bus.get_object(BLUEZ, "/org/bluez"), "org.bluez.ProfileManager1")
    options = {"Name": "Object Push", "Role": "server", "Channel": dbus.UInt16(channel),
               "RequireAuthentication": False, "RequireAuthorization": False,
               "AutoConnect": False}
    try:
        manager.RegisterProfile(path, OPP_UUID, options)
    except dbus.exceptions.DBusException as error:
        tell(link, f"error {error.get_dbus_name()}: {error.get_dbus_message()}")
        return 1

    def stop(*_: object) -> bool:
        loop.quit()
        return False
    try:
        tell(link, f"registered {path} {channel}")
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, stop)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, stop)
        GLib.io_add_watch(link.fileno(), GLib.PRIORITY_DEFAULT,
                          GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, stop)
        loop.run()
    finally:
        with contextlib.suppress(dbus.exceptions.DBusException):    # released already
            manager.UnregisterProfile(path)
    return 0


def main(argv: list[str]) -> int:
    link = socket.socket(fileno=int(argv[0]))
    DBusGMainLoop(set_as_default=True)
    try:
        return serve(dbus.SystemBus(), link, int(argv[1]))
    except (dbus.exceptions.DBusException, OSError) as error:
        tell(link, f"error {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
