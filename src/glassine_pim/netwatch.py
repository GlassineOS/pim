# SPDX-License-Identifier: GPL-2.0-or-later
"""When to sync without being asked (FR-041): the network coming up (NetworkManager on the
system bus; without it the network counts as up) and the device waking (seen as a jump of the
boot clock against the monotonic clock, which stops while the device sleeps; nothing here
wakes a sleeping device)."""

import os
import time

from gi.repository import Gio, GLib

NM = "org.freedesktop.NetworkManager"
NM_PATH = "/org/freedesktop/NetworkManager"
CONNECTED = (50, 60, 70)   # NM_STATE_CONNECTED_LOCAL, _SITE, _GLOBAL


class NetWatch:
    def __init__(self, on_up, on_wake):
        self.on_up, self.on_wake = on_up, on_wake
        self.online = True
        self.conn = None
        self._skew = self._sleep_skew()
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error:
            self.conn = None
        if self.conn is not None:
            self.conn.signal_subscribe(NM, NM, "StateChanged", NM_PATH, None, Gio.DBusSignalFlags.NONE,
                                       self._state_changed)
            self.conn.signal_subscribe("org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                                       "/org/freedesktop/DBus", NM, Gio.DBusSignalFlags.NONE, self._owner)
            self._read_state()
        GLib.timeout_add_seconds(int(os.environ.get("GLASSINE_PIM_WAKE_CHECK", "120")), self._check_wake)

    def _read_state(self):
        try:
            r = self.conn.call_sync(NM, NM_PATH, "org.freedesktop.DBus.Properties", "Get",
                                    GLib.Variant("(ss)", (NM, "State")), None, Gio.DBusCallFlags.NO_AUTO_START,
                                    5000, None)
            self._set(r.unpack()[0] in CONNECTED)
        except GLib.Error:
            self._set(True)     # no NetworkManager: nothing says the network is down

    def _owner(self, conn, sender, path, iface, sig, params):
        self._read_state()

    def _state_changed(self, conn, sender, path, iface, sig, params):
        self._set(params.unpack()[0] in CONNECTED)

    def _set(self, online):
        was = self.online
        self.online = online
        if online and not was:
            self.on_up()

    @staticmethod
    def _sleep_skew():
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)

    def _check_wake(self):
        skew = self._sleep_skew()
        if skew - self._skew > 30:
            self._skew = skew
            self.on_wake()
        else:
            self._skew = skew
        return True
