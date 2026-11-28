# SPDX-License-Identifier: GPL-2.0-or-later
"""The desktop's calendar layer (Evolution Data Server) as one more client of the store
(decision 0017, FR-013): one source per collection, pointing at the store, added, renamed and
removed with the collections; its password in the Secret Service under EDS's own schema; its
default sources following the store's defaults; and a refresh as soon as another client
changes a collection, so EDS doesn't wait for its poll (decision 0017, check 2).

EDS gets no account of its own and never a connection to an outside server: every source
here is the store on 127.0.0.1."""

import configparser
import io
import os

from gi.repository import Gio, GLib

from . import secrets

PREFIX = "glassine-pim-"
EDS_BUS = "org.gnome.evolution.dataserver.Sources5"
DEFAULT_KEYS = {"event": "default-calendar", "todo": "default-task-list",
                "journal": "default-memo-list", "contact": "default-address-book"}
EXTENSION = {"event": "Calendar", "todo": "Task List", "journal": "Memo List"}


def installed():
    """EDS's source registry can be started on the session bus."""
    if os.environ.get("GLASSINE_PIM_EDS") in ("0", "1"):
        return os.environ["GLASSINE_PIM_EDS"] == "1"
    dirs = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    return any(os.path.exists(os.path.join(d, "dbus-1", "services", EDS_BUS + ".service")) for d in dirs)


def sources_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "evolution", "sources")


def uid_of(href):
    return PREFIX + href.strip("/").split("/")[-1]


def source_text(store, c):
    cp = configparser.RawConfigParser()
    cp.optionxform = str
    cp["Data Source"] = {"DisplayName": c["name"], "Enabled": "true",
                         "Parent": "caldav-stub" if c["type"] == "calendar" else "carddav-stub"}
    if c["type"] == "calendar":
        for k in c["kinds"]:
            ext = {"BackendName": "caldav", "Selected": "true"}
            if c.get("color"):
                ext["Color"] = c["color"][:7]
            cp[EXTENSION[k]] = ext
    else:
        cp["Address Book"] = {"BackendName": "carddav"}
    cp["Authentication"] = {"Host": "127.0.0.1", "Port": str(store.port), "User": "me",
                            "Method": "plain/password", "RememberPassword": "true",
                            "ProxyUid": "system-proxy", "IsExternal": "false"}
    cp["Security"] = {"Method": "none"}
    cp["Offline"] = {"StaySynchronized": "true"}
    # the store tells EDS of other clients' changes; the poll is only a fallback
    cp["Refresh"] = {"Enabled": "true", "IntervalMinutes": "30"}
    cp["WebDAV Backend"] = {"ResourcePath": c["href"], "DisplayName": c["name"], "AvoidIfmatch": "false",
                            "CalendarAutoSchedule": "false"}
    out = io.StringIO()
    cp.write(out, space_around_delimiters=False)
    return out.getvalue()


class Eds:
    def __init__(self, daemon):
        self.d = daemon
        self.store = daemon.store
        self.conn = None
        self.pending = {}           # source uid -> timeout id (refresh debounce)
        self.store.listeners.append(self._changed)
        self.store.collection_listeners.append(self.sync_sources)
        self.sync_sources()

    def on_bus(self, conn):
        self.conn = conn

    # sources
    def sync_sources(self):
        d = sources_dir()
        os.makedirs(d, exist_ok=True)
        want = {}
        for c in self.store.collections():
            want[uid_of(c["href"]) + ".source"] = source_text(self.store, c)
        for name in os.listdir(d):
            if name.startswith(PREFIX) and name.endswith(".source") and name not in want:
                os.unlink(os.path.join(d, name))
                self._forget(name[:-len(".source")])
        for name, text in want.items():
            path = os.path.join(d, name)
            try:
                with open(path, encoding="utf-8") as f:
                    same = f.read() == text
            except FileNotFoundError:
                same = False
            if not same:
                # the password first: EDS asks for it as soon as it sees the source
                self._password(name[:-len(".source")])
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(text)
                os.replace(tmp, path)
        self.sync_defaults()

    def _password(self, uid):
        if not self.store.passwords.get("me"):
            return
        try:
            cur = secrets.lookup(secrets.EDS, {"e-source-uid": uid})
            if cur != self.store.passwords["me"]:
                secrets.store(secrets.EDS, {"e-source-uid": uid}, "Calendars and contacts on this device",
                              self.store.passwords["me"])
        except secrets.Unavailable:
            pass

    def refresh_passwords(self):
        for c in self.store.collections():
            self._password(uid_of(c["href"]))

    def _forget(self, uid):
        try:
            secrets.clear(secrets.EDS, {"e-source-uid": uid})
        except secrets.Unavailable:
            pass

    # the store's defaults are EDS's defaults (FR-011): new entries from GNOME apps land there
    def sync_defaults(self):
        src = Gio.SettingsSchemaSource.get_default()
        if src is None or src.lookup("org.gnome.Evolution.DefaultSources", True) is None:
            return
        s = Gio.Settings.new("org.gnome.Evolution.DefaultSources")
        for kind, href in self.store.defaults().items():
            uid = uid_of(href)
            if s.get_string(DEFAULT_KEYS[kind]) != uid:
                s.set_string(DEFAULT_KEYS[kind], uid)
        Gio.Settings.sync()

    # refresh EDS when another client changed a collection (not EDS itself): EDS polls a
    # single source on its own schedule, so the store asks its running backend to refresh
    def _changed(self, ev):
        if ev.get("agent", "").startswith("Evolution") or not ev.get("item"):
            return
        c = self.store.collection(ev["collection"])
        if c is None:
            return
        kinds = [ev["kind"]] if ev.get("kind") in c["kinds"] else c["kinds"]
        for k in kinds:
            key = (uid_of(ev["collection"]), k)
            if key not in self.pending:
                self.pending[key] = GLib.timeout_add(300, self._refresh, key)

    def _refresh(self, key):
        self.pending.pop(key, None)
        uid, kind = key
        bus_name, path, iface, method = FACTORY[kind]
        if self.conn is not None:
            # NO_AUTO_START: an EDS that isn't running reads the store when it starts
            self.conn.call(bus_name, path, iface, method, GLib.Variant("(s)", (uid,)), GLib.VariantType("(ss)"),
                           Gio.DBusCallFlags.NO_AUTO_START, 10000, None, self._opened, kind)
        return False

    def _opened(self, conn, res, kind):
        try:
            obj, name = conn.call_finish(res).unpack()
        except GLib.Error:
            return
        iface = BACKEND[kind]
        conn.call(name, obj, iface, "Refresh", None, None, Gio.DBusCallFlags.NONE, 30000, None,
                  lambda c, r, _d: self._close(c, r, name, obj, iface), None)

    def _close(self, conn, res, name, obj, iface):
        try:
            conn.call_finish(res)
        except GLib.Error:
            pass
        conn.call(name, obj, iface, "Close", None, None, Gio.DBusCallFlags.NONE, 10000, None, None, None)


_CAL = ("org.gnome.evolution.dataserver.Calendar8", "/org/gnome/evolution/dataserver/CalendarFactory",
        "org.gnome.evolution.dataserver.CalendarFactory")
FACTORY = {"event": _CAL + ("OpenCalendar",), "todo": _CAL + ("OpenTaskList",), "journal": _CAL + ("OpenMemoList",),
           "contact": ("org.gnome.evolution.dataserver.AddressBook10", "/org/gnome/evolution/dataserver/AddressBookFactory",
                       "org.gnome.evolution.dataserver.AddressBookFactory", "OpenAddressBook")}
BACKEND = {"event": "org.gnome.evolution.dataserver.Calendar", "todo": "org.gnome.evolution.dataserver.Calendar",
           "journal": "org.gnome.evolution.dataserver.Calendar", "contact": "org.gnome.evolution.dataserver.AddressBook"}
