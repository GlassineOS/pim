# SPDX-License-Identifier: GPL-2.0-or-later
"""The account service's side of the store: its credentials, the listening socket, starting
the store on the first connection (FR-004), the change feed, and what the store holds (read
from its files, so asking never starts it)."""

import errno
import json
import os
import random
import secrets as pysecrets
import socket
import subprocess
import sys
import urllib.parse

from gi.repository import GLib

from .. import paths, secrets
from . import radicale_glue
from .worker import DEFAULTS

KINDS = ("event", "todo", "journal", "contact")
COMP_KIND = {"VEVENT": "event", "VTODO": "todo", "VJOURNAL": "journal"}
CALENDAR, CONTACTS = "/me/calendar/", "/me/contacts/"
PORT_RANGE = (40000, 59999)


def log(msg):
    print("glassine-pim: " + msg, file=sys.stderr, flush=True)


class Store:
    def __init__(self):
        self.state = paths.ensure(paths.state_dir())
        paths.ensure(paths.data_dir())
        self.run = paths.ensure(paths.runtime_dir())
        self.meta_path = os.path.join(self.state, "collections.json")
        self.listeners = []         # f(event) for each change the store accepted
        self.collection_listeners = []
        self.worker = None
        self.watch = None
        self.feed_watch = None
        self.persistent_secret = True
        self.ready = False          # the running store has made its collections
        self._credentials()
        self._socket()
        self._meta_defaults()

    # credentials (FR-002): made here, never shown, kept in the Secret Service
    def _credentials(self):
        me = None
        try:
            me = secrets.lookup(secrets.STORE, {"user": "me"})
            if not me:
                me = pysecrets.token_urlsafe(32)
                secrets.store(secrets.STORE, {"user": "me"}, "Calendars and contacts on this device", me)
        except secrets.Unavailable as e:
            # the store still works on the device for this session (spec edge case); clients
            # that keep the password (the desktop's calendar layer) get it again next session
            log("secret storage unavailable (%s); the store's password lasts this session only" % e)
            me = pysecrets.token_urlsafe(32)
            self.persistent_secret = False
        self.passwords = {"me": me, "sync": pysecrets.token_urlsafe(32)}
        users = {}
        for u, pw in self.passwords.items():
            salt = pysecrets.token_hex(16)
            users[u] = {"salt": salt, "hash": radicale_glue.password_hash(salt, pw)}
        self.users_path = os.path.join(self.run, "store-users.json")
        paths.write_json(self.users_path, users)

    # the socket: 127.0.0.1 only (FR-002), the same port across sessions when it is free
    def _socket(self):
        conf_path = os.path.join(self.state, "store.json")
        conf = paths.read_json(conf_path, {})
        port = conf.get("port")
        rnd = random.Random()
        for attempt in range(50):
            if not port:
                port = rnd.randint(*PORT_RANGE)
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError as e:
                s.close()
                if e.errno != errno.EADDRINUSE:
                    raise
                port = None
                continue
            s.listen(64)
            s.set_inheritable(True)
            self.sock, self.port = s, port
            if conf.get("port") != port:
                conf["port"] = port
                paths.write_json(conf_path, conf)
            return
        raise RuntimeError("no free port on 127.0.0.1")

    def url(self, href="/me/"):
        return "http://127.0.0.1:%d%s" % (self.port, href)

    def start(self):
        """Watch the socket: the store starts when a client connects."""
        self._arm()

    def _arm(self):
        if self.watch is None and self.worker is None:
            self.watch = GLib.io_add_watch(self.sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, self._incoming)

    def _incoming(self, fd, cond):
        self.watch = None
        self.spawn()
        return False

    def spawn(self):
        if self.worker is not None:
            return
        if self.watch is not None:
            GLib.source_remove(self.watch)
            self.watch = None
        r, w = os.pipe()
        env = dict(os.environ)
        env.update({"GLASSINE_PIM_LISTEN_FD": str(self.sock.fileno()), "GLASSINE_PIM_FEED_FD": str(w),
                    "GLASSINE_PIM_USERS": self.users_path})
        env["PYTHONPATH"] = os.pathsep.join(p for p in [os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), env.get("PYTHONPATH", "")] if p)
        logf = open(os.path.join(self.state, "store.log"), "ab")
        self.worker = subprocess.Popen([sys.executable, "-m", "glassine_pim.store.worker"], env=env,
                                       pass_fds=(self.sock.fileno(), w), stdin=subprocess.DEVNULL,
                                       stdout=logf, stderr=logf)
        logf.close()
        os.close(w)
        self._feed_buf = b""
        self._feed_fd = r
        self.feed_watch = GLib.io_add_watch(r, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, self._feed)
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, self.worker.pid, self._ended)

    def _feed(self, fd, cond):
        data = os.read(fd, 65536) if cond & GLib.IO_IN else b""
        if not data:
            os.close(fd)
            self.feed_watch = None
            return False
        self._feed_buf += data
        while b"\n" in self._feed_buf:
            line, self._feed_buf = self._feed_buf.split(b"\n", 1)
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("event") == "ready":
                self.ready = True
            elif "method" in ev:
                self._changed(ev)
        return True

    def _ended(self, pid, status):
        self.worker = None
        self.ready = False
        self._arm()

    def stop(self):
        if self.worker is not None:
            self.worker.terminate()
            try:
                self.worker.wait(5)
            except subprocess.TimeoutExpired:
                self.worker.kill()

    def _changed(self, ev):
        path = urllib.parse.unquote(ev["path"])
        parts = [p for p in path.split("/") if p]
        ev["collection"] = "/" + "/".join(parts[:2]) + "/" if len(parts) >= 2 else "/"
        ev["item"] = path if len(parts) >= 3 else ""
        if ev["method"] == "MOVE" and ev.get("to"):
            dest = urllib.parse.unquote(urllib.parse.urlsplit(ev["to"]).path)
            dparts = [p for p in dest.split("/") if p]
            ev["to_collection"] = "/" + "/".join(dparts[:2]) + "/" if len(dparts) >= 2 else "/"
            ev["to_item"] = dest
        for f in list(self.listeners):
            try:
                f(ev)
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()
        if not ev["item"] and ev["method"] in ("MKCOL", "MKCALENDAR", "DELETE", "PROPPATCH", "MOVE"):
            self.collections_changed()

    def collections_changed(self):
        for f in list(self.collection_listeners):
            f()

    # what the store holds, from its files (reading never starts it)
    def _coll_dir(self, href):
        return os.path.join(paths.store_root(), "collection-root", *[p for p in href.split("/") if p])

    def meta(self):
        return paths.read_json(self.meta_path, {"collections": {}, "defaults": {}})

    def save_meta(self, m):
        paths.write_json(self.meta_path, m)

    def _meta_defaults(self):
        m = self.meta()
        changed = False
        for kind in KINDS:
            if kind not in m["defaults"]:
                m["defaults"][kind] = CONTACTS if kind == "contact" else CALENDAR
                changed = True
        if changed:
            self.save_meta(m)

    def collections(self):
        root = self._coll_dir("/me/")
        m = self.meta()["collections"]
        out = []
        try:
            names = sorted(os.listdir(root))
        except FileNotFoundError:
            names = []
        for name in names:
            d = os.path.join(root, name)
            props = paths.read_json(os.path.join(d, ".Radicale.props"), None)
            if props is None or not os.path.isdir(d):
                continue
            href = "/me/%s/" % name
            tag = props.get("tag")
            if tag == "VCALENDAR":
                comps = props.get("C:supported-calendar-component-set") or "VEVENT,VTODO,VJOURNAL"
                kinds = [COMP_KIND[c] for c in comps.split(",") if c in COMP_KIND]
                typ = "calendar"
            elif tag == "VADDRESSBOOK":
                kinds, typ = ["contact"], "addressbook"
            else:
                continue
            info = m.get(href, {})
            count = sum(1 for f in os.listdir(d) if not f.startswith("."))
            c = {"href": href, "url": self.url(href), "type": typ,
                 "name": props.get("D:displayname") or name, "kinds": kinds,
                 "read_only": bool(info.get("read_only")), "account": info.get("account", ""),
                 "on_this_device": href in DEFAULTS, "count": count}
            color = props.get("ICAL:calendar-color")
            if color:
                c["color"] = color
            out.append(c)
        return out

    def collection(self, href):
        for c in self.collections():
            if c["href"] == href:
                return c
        return None

    def defaults(self):
        return dict(self.meta()["defaults"])
