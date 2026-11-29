# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-pim: the account service of pim spec 001. One per person's session, on the session
bus as org.glassine.Pim1. It holds the store's socket (the store starts on the first
connection), tells clients of changes, and keeps the account list."""

import os
import signal
import sys

from gi.repository import Gio, GLib

import threading

from . import accounts, bus, caller, eds, flow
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

    def SetDefault(self, kind, href, invocation=None):
        # an app's own choice of where its new items go (planner spec 002 FR-002): every client
        self.d.accounts.set_default(kind, href)


class AccountsInterface:
    """Settings' side (shell spec 014) and every app's read side (planner spec 002)."""

    # what changes the account list, an account or the defaults: Settings alone (FR-020)
    SETTINGS_ONLY = frozenset(("StartFlow", "Reconnect", "Rename", "SetPaused", "SyncNow", "SetDefault",
                               "SetCollectionEnabled", "Remove", "RestoreReplaced", "Import"))
    # what only Settings' pages read: Settings alone too; apps read the list and each account's
    # status (with its waiting and refused counts)
    SETTINGS_READS = frozenset(("GetRemovalInfo", "ListReplaced", "ListRefused", "ListWaiting",
                                "InspectImport"))

    def __init__(self, daemon):
        self.d = daemon
        self.a = daemon.accounts

    def properties(self):
        return {"Version": GLib.Variant("u", VERSION)}

    def _later(self, invocation, method, value_of=lambda r: None):
        def done(*args):
            err = args[-1] if args else None
            if err:
                bus.fail(invocation, err if isinstance(err, bus.Error) else bus.Error("Failed", accounts_words(err)))
            else:
                bus.reply(invocation, self.d.exported["accounts"].info, method, value_of(args[0] if len(args) > 1
                                                                                       else None))
        return done

    def allow(self, sender, method):
        if method in self.SETTINGS_READS and not self.d.callers.is_settings(sender):
            raise bus.Error("NotAllowed", "Only Settings reads this.")
        return method not in self.SETTINGS_ONLY or self.d.callers.is_settings(sender)

    def ListAccounts(self, invocation=None):
        return [bus.dictv(self.a.describe(i)) for i in self.a.ids()]

    def GetAccount(self, aid, invocation=None):
        return bus.dictv(self.a.describe(aid))

    def StartFlow(self, kind, invocation=None):
        return self.d.flows.start(kind, invocation.get_sender() if invocation else None)

    def Reconnect(self, aid, invocation=None):
        a = self.a.get(aid)
        return self.d.flows.start(a["kind"], invocation.get_sender() if invocation else None, reconnect=aid)

    def Rename(self, aid, name, invocation=None):
        self.a.rename(aid, name)

    def SetPaused(self, aid, paused, invocation=None):
        self.a.set_paused(aid, paused)

    def SyncNow(self, aid, invocation=None):
        self.a.sync_now(aid)

    def SetDefault(self, kind, href, invocation=None):
        self.a.set_default(kind, href)

    def SetCollectionEnabled(self, aid, remote, on, keep, invocation=None):
        self.a.set_collection(aid, remote, on, keep, self._later(invocation, "SetCollectionEnabled"))
        return bus.ASYNC

    def GetRemovalInfo(self, aid, invocation=None):
        return bus.dictv(self.a.removal_info(aid))

    def Remove(self, aid, keep, invocation=None):
        self.a.remove(aid, keep, self._later(invocation, "Remove"))
        return bus.ASYNC

    def ListReplaced(self, aid, invocation=None):
        return [bus.dictv(r) for r in self.a.list_replaced(aid)]

    def RestoreReplaced(self, aid, vid, invocation=None):
        self.a.restore(aid, vid, self._later(invocation, "RestoreReplaced"))
        return bus.ASYNC

    def ListRefused(self, aid, invocation=None):
        return [bus.dictv(r) for r in self.a.list_refused(aid)]

    def ListWaiting(self, aid, invocation=None):
        return [bus.dictv(r) for r in self.a.list_waiting(aid)]

    def InspectImport(self, path, invocation=None):
        return bus.dictv(self.a.inspect_import(path))

    def Import(self, path, href, invocation=None):
        self.a.import_file(path, href, self._later(invocation, "Import", lambda r: (r[0], r[1])))
        return bus.ASYNC


def accounts_words(err):
    return str(err).rstrip(".") or type(err).__name__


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
        self.accounts = accounts.Accounts(self)
        self.flows = flow.Flows(self)

    def run_store_job(self, job, after):
        """job() in a thread (it talks to the store, which this loop starts); after(result,
        error) back on the main loop."""
        def run():
            try:
                res, err = job(), None
            except Exception as e:  # noqa: BLE001 -- handed to after()
                res, err = None, e
            GLib.idle_add(lambda: (after(res, err), False)[1])
        threading.Thread(target=run, daemon=True).start()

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
        self.callers = caller.Callers(conn)
        self.exported["store"] = bus.Exported(conn, bus.PATH, "org.glassine.Pim1.Store", StoreInterface(self))
        a = AccountsInterface(self)
        self.exported["accounts"] = bus.Exported(conn, bus.PATH, "org.glassine.Pim1.Accounts", a, a.allow)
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
