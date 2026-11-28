# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-pim: the account service of pim spec 001. One per person's session, on the session
bus as org.glassine.Pim1. It holds the store's socket (the store starts on the first
connection), tells clients of changes, and keeps the account list."""

import os
import signal
import sys

from gi.repository import Gio, GLib

from . import bus, eds
from .store.manager import Store

VERSION = 1


class StoreInterface:
    def __init__(self, daemon):
        self.d = daemon

    def properties(self):
        return {"Version": GLib.Variant("u", VERSION)}

    def GetAccess(self, invocation=None):
        s = self.d.store
        return (s.url(), "me", s.passwords["me"])

    def ListCollections(self, invocation=None):
        return [bus.dictv(c) for c in self.d.store.collections()]

    def GetDefaults(self, invocation=None):
        return self.d.store.defaults()


class Daemon:
    def __init__(self):
        self.loop = GLib.MainLoop()
        self.store = Store()
        self.exported = {}
        self.conn = None
        self.store.listeners.append(self._store_changed)
        self.store.collection_listeners.append(self._collections_changed)
        self.modules = []
        if eds.installed():
            self.modules.append(eds.Eds(self))

    def run(self):
        self.store.start()
        if not os.path.isdir(self.store._coll_dir("/me/calendar/")):
            # first start: the store makes the on-this-device collections before anyone asks
            self.store.spawn()
            ctx = self.loop.get_context()
            end = GLib.get_monotonic_time() + 20 * 1000000
            while not self.store.ready and GLib.get_monotonic_time() < end:
                ctx.iteration(True)
            self.store.collections_changed()
        self.owner = Gio.bus_own_name(Gio.BusType.SESSION, bus.NAME, Gio.BusNameOwnerFlags.NONE,
                                      self._bus_acquired, None, self._name_lost)
        for sig in (signal.SIGTERM, signal.SIGINT):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)
        self.loop.run()
        for m in self.modules:
            getattr(m, "stop", lambda: None)()
        self.store.stop()
        return 0

    def _quit(self):
        self.loop.quit()
        return False

    def _bus_acquired(self, conn, name):
        self.conn = conn
        self.exported["store"] = bus.Exported(conn, bus.PATH, "org.glassine.Pim1.Store", StoreInterface(self))
        for m in self.modules:
            getattr(m, "on_bus", lambda c: None)(conn)

    def _name_lost(self, conn, name):
        if self.conn is None:
            print("glassine-pim: another account service already runs for this person", file=sys.stderr)
        self.loop.quit()

    def emit(self, key, signal_name, sig, *args):
        e = self.exported.get(key)
        if e:
            e.emit(signal_name, sig, *args)

    def _store_changed(self, ev):
        what = {"PUT": "put", "DELETE": "delete", "MOVE": "move", "PROPPATCH": "props",
                "MKCOL": "created", "MKCALENDAR": "created"}[ev["method"]]
        if what == "move":
            self.emit("store", "Changed", "sss", ev["collection"], ev["item"], "delete")
            self.emit("store", "Changed", "sss", ev.get("to_collection", ""), ev.get("to_item", ""), "put")
        else:
            self.emit("store", "Changed", "sss", ev["collection"], ev["item"], what)

    def _collections_changed(self):
        self.emit("store", "CollectionsChanged", "")


def main(argv=None):
    return Daemon().run()


if __name__ == "__main__":
    sys.exit(main())
