# SPDX-License-Identifier: GPL-2.0-or-later
"""The connection flow (pim spec 001 FR-030-FR-039): one object on the bus per run, a state
Settings shows and the inputs it passes on. Network work runs in a thread; the state changes
on the main loop. Leaving before Adding leaves nothing behind (FR-038): the flow holds its
inputs in memory only, and an app password the server granted is given back."""

import threading
import time

from gi.repository import Gio, GLib

from . import bus, dav, discovery, paths

LOGIN_WAIT = paths.seconds("LOGIN_WAIT", 20 * 60)
POLL = paths.seconds("LOGIN_POLL", 2)
IDLE = paths.seconds("FLOW_IDLE", 60 * 60)

KIND_WORDS = {"event": "events", "todo": "to-dos", "journal": "journal entries", "contact": "contacts"}
INPUT_STATES = ("address", "confirm-host", "certificate", "browser", "password", "choose", "leaves")
ENDED = ("done", "exists", "cancelled", "failed", "timed-out")


class Flow:
    def __init__(self, manager, n, kind, sender, reconnect=None):
        self.m = manager
        self.d = manager.d
        self.accounts = manager.d.accounts
        self.path = "%s/Flow/%d" % (bus.PATH, n)
        self.kind = kind
        self.reconnect = reconnect          # an account id: sign in again / trust a new certificate
        self.gen = 0                        # each step's work carries its generation; Back/Cancel bump it
        self.state = "address"
        self.words = ""
        self.address = ""
        self.user = ""
        self.password = None
        self.base = self.path_typed = self.domain = None
        self.accepted = set()
        self.pins = {}
        self.pending_host = None
        self.fingerprint = None
        self.cert_host = None
        self.login = None                   # (url, endpoint, token)
        self.granted = None                 # Nextcloud's (loginName, appPassword) before it is used
        self.found = None
        self.remote = []
        self.chosen = []
        self.defaults = {}
        self.history = []
        self.exists = None
        self.account = None
        self.last_call = time.monotonic()
        self.sender = sender                # the unique bus name that started it: the only one it answers
        self.exported = bus.Exported(self.d.conn, self.path, "org.glassine.Pim1.Flow", self, self._allow)
        self.watch = Gio.bus_watch_name_on_connection(self.d.conn, sender, Gio.BusNameWatcherFlags.NONE, None,
                                                      lambda *a: self._vanished()) if sender else 0
        self.idle = GLib.timeout_add_seconds(60, self._idle_check)
        if reconnect:
            a = self.accounts.get(reconnect)
            self.address, self.user = a["base"], a["user"]
            self.base, self.path_typed, self.domain = a["base"], a.get("principal") or "/", a["host"]
            self.accepted.add(a["host"])
            self._go("finding")
            self._find()

    def _allow(self, sender, method):
        if self.sender and sender != self.sender:
            raise bus.Error("NotAllowed", "This flow belongs to the window that started it.")
        return True

    # what Settings reads
    def describe(self):
        s = {"state": self.state, "kind": self.kind, "words": self.words, "address": self.address,
             "user": self.user, "can_back": bool(self.history) and self.state not in ENDED + ("finding", "adding")}
        if self.reconnect:
            s["reconnect"] = self.reconnect
        if self.state == "confirm-host":
            s["host"] = self.pending_host
        if self.state == "certificate":
            s["host"], s["fingerprint"] = self.cert_host, self.fingerprint
        if self.state == "browser" and self.login:
            s["login_url"] = self.login[0]
        if self.state in ("choose", "leaves"):
            on = {x["remote"] for x in self.chosen}
            s["collections"] = [dict(c, on=c["remote"] in on) for c in self.remote]
            s["defaults"] = dict(self.defaults)
        if self.state == "leaves":
            s["host"] = discovery.host_of(self.found["base"])
            s["copy_count"] = self.accounts.copy_count(set(self.defaults))
        if self.state == "exists":
            s["account"] = self.exists
        if self.state == "done":
            s["account"] = self.account
        return s

    def properties(self):
        return {}

    def _go(self, state, words=""):
        if self.state in INPUT_STATES and state != self.state and state not in ENDED + ("finding", "adding"):
            self.history.append(self.state)
        self.state, self.words = state, words
        self.exported.emit("StateChanged", "a{sv}", bus.dictv(self.describe()))
        if state in ENDED:
            GLib.timeout_add_seconds(60, self._drop)

    def _need(self, *states):
        self.last_call = time.monotonic()
        if self.state not in states:
            raise bus.Error("WrongState", "The flow isn't at that step.")

    def _work(self, fn, after):
        """Run fn in a thread; after(result, error) on the main loop, unless the flow moved on."""
        gen = self.gen

        def run():
            try:
                res, err = fn(), None
            except Exception as e:  # noqa: BLE001 -- turned into a state
                res, err = None, e
            GLib.idle_add(lambda: (after(res, err) if gen == self.gen else None, False)[1])

        threading.Thread(target=run, daemon=True).start()

    def _conn(self, base, auth=None):
        host = discovery.host_of(base)
        if host not in self.accepted:
            raise discovery.OtherHost(host, base)
        return dav.Connection(base, auth, self.pins.get(host))

    # the inputs
    def GetState(self, invocation=None):
        self.last_call = time.monotonic()
        return bus.dictv(self.describe())

    def SubmitAddress(self, address, invocation=None):
        self._need("address", "failed")
        self.address = address
        self.history = []
        try:
            self.base, self.path_typed, self.domain = discovery.parse_address(address, self.kind)
        except discovery.Insecure:
            self._go("address", "This address isn't encrypted (http). Only https addresses can be used.")
            return None
        except discovery.NotFound:
            self._go("address", "That isn't an address. Type the server's address, such as example.org.")
            return None
        self.accepted = {discovery.host_of(self.base)}
        self.pins = {}
        self.history = ["address"]
        self._go("finding")
        self._find()
        return None

    def AcceptHost(self, invocation=None):
        self._need("confirm-host")
        self.accepted.add(self.pending_host)
        self._go("finding")
        self._resume()
        return None

    def TrustCertificate(self, invocation=None):
        self._need("certificate")
        self.pins[self.cert_host] = self.fingerprint
        self._go("finding")
        self._resume()
        return None

    def SubmitPassword(self, user, password, invocation=None):
        self._need("password")
        if not user.strip() or not password:
            self._go("password", "Type the user name and the password.")
            return None
        self.user, self.password = user.strip(), password
        self._go("finding")
        self._signed_in()
        return None

    def Choose(self, on, defaults, invocation=None):
        self._need("choose")
        by = {c["remote"]: c for c in self.remote}
        chosen = [by[h] for h in on if h in by]
        if not chosen:
            raise bus.Error("Invalid", "Turn on at least one calendar or address book.")
        dflt = {}
        for kind, href in defaults.items():
            c = by.get(href)
            if not href:
                continue
            if c is None or c not in chosen or kind not in c["kinds"] or c["read_only"]:
                raise bus.Error("Invalid", "That collection doesn't take new %s." % KIND_WORDS.get(kind, kind))
            dflt[kind] = href
        self.chosen, self.defaults = chosen, dflt
        kept = [KIND_WORDS[k] for k in ("event", "todo", "journal", "contact")
                if not any(k in c["kinds"] for c in chosen)]
        words = ""
        if kept:
            words = "No calendar or address book of this account takes %s; new ones stay where they go now." \
                % _join(kept)
        self._go("leaves", words)
        return None

    def Confirm(self, copy, invocation=None):
        self._need("leaves")
        host = discovery.host_of(self.found["base"])
        rec = {"kind": self.kind, "name": "%s@%s" % (self.user, host), "base": self.found["base"], "host": host,
               "user": self.user, "pin": self.pins.get(host), "principal": self.found["principal"],
               "caldav_home": self.found["caldav_home"], "carddav_home": self.found["carddav_home"],
               "remote_collections": self.remote}
        secret = self.password
        self._go("adding")
        gen = self.gen

        def done(aid, err):
            if gen != self.gen:
                return
            if err:
                self._go("failed", "The account couldn't be added: %s." % _plain(err))
                return
            self.granted = None
            self.password = None
            self.account = aid
            self._go("done")

        self.accounts.add(rec, secret, self.chosen, self.defaults, bool(copy), done)
        return None

    def Back(self, invocation=None):
        self.last_call = time.monotonic()
        if self.state in ENDED + ("adding",) and self.state != "failed":
            raise bus.Error("WrongState", "The flow can't go back from here.")
        self.gen += 1
        prev = self.history.pop() if self.history else "address"
        if prev in ("confirm-host", "certificate", "browser") or self.state == "failed":
            prev = "address"
            self.history = []
        if prev in ("address", "password"):
            # the sign-in will be done again: a granted app password goes back, a typed one is dropped
            self._give_back()
            self.password = None
        self.state, self.words = prev, ""
        self.exported.emit("StateChanged", "a{sv}", bus.dictv(self.describe()))
        return None

    def Cancel(self, invocation=None):
        self.last_call = time.monotonic()
        if self.state in ENDED:
            return None
        if self.state == "adding":
            raise bus.Error("WrongState", "The account is being added.")
        self._end("cancelled")
        return None

    # the steps
    def _find(self):
        """Before any sign-in: is the host there, and is its certificate trusted? (The service
        itself is found with the sign-in: servers answer discovery only to someone signed in.)"""
        base, domain = self.base, self.domain

        def work():
            conn = self._conn(base)
            try:
                conn.request("OPTIONS", "/", None, {}, auth=False)
            except dav.Unreachable:
                if discovery.has_srv(domain):
                    return "srv"        # only the domain's DNS names the service
                raise
            finally:
                conn.close()
            return "ok"

        self._work(work, self._probed)

    def _resume(self):
        if self.password is not None or self.granted:
            self._signed_in()
        else:
            self._find()

    def _trouble(self, err):
        """A state for a failure every step shares; True when handled."""
        if isinstance(err, discovery.OtherHost):
            self.pending_host = err.host
            self._go("confirm-host", "The service for this address is at %s. Go on with it?" % err.host)
        elif isinstance(err, (dav.Untrusted, dav.CertificateChanged)):
            self.fingerprint = err.fingerprint
            self.cert_host = err.host
            words = ("The certificate of %s changed." if isinstance(err, dav.CertificateChanged)
                     else "The system doesn't trust the certificate of %s.") % err.host
            self._go("certificate", words + " Trust this one certificate for this account only if its "
                                            "fingerprint is the one the server's owner gave you.")
        elif isinstance(err, dav.Unreachable):
            self.history = []
            self._go("address", "Can't reach %s." % discovery.host_of(self.base))
        elif isinstance(err, discovery.NotFound):
            self.history = []
            self._go("address", "No calendar or contacts service was found at this address. "
                                "Type the service's full address.")
        else:
            return False
        return True

    def _probed(self, res, err):
        if err is not None:
            if not self._trouble(err):
                self._go("address", "Something went wrong: %s." % _plain(err))
            return
        if self.kind == "nextcloud" and res == "ok":
            self._start_browser()
            return
        self._go("password", "An app password is better than your main password, where your provider "
                             "offers one.")

    def _start_browser(self):
        base = self.base

        def work():
            return discovery.nextcloud_login(self._conn(base))

        def after(login, err):
            if err is not None:
                if not self._trouble(err):
                    self._go("address", "Something went wrong: %s." % _plain(err))
                return
            if login is None:
                if self.reconnect:
                    self._go("password", "")
                    return
                self._go("address", "This doesn't look like a Nextcloud server. Choose “Other server” for "
                                    "other servers.")
                return
            self.login = login
            self._go("browser", "Sign in in the web browser. This waits for the server to answer.")
            try:
                Gio.AppInfo.launch_default_for_uri(login[0], None)
            except GLib.Error:
                pass        # no browser: Settings shows the link and its code
            self._poll(time.monotonic() + LOGIN_WAIT)

        self._work(work, after)

    def _poll(self, end):
        gen = self.gen
        url, endpoint, token = self.login
        base = self.base

        def tick():
            if gen != self.gen or self.state != "browser":
                return False
            if time.monotonic() > end:
                self._end("timed-out", "Nobody signed in within 20 minutes.")
                return False

            def work():
                return discovery.nextcloud_poll(self._conn(base), endpoint, token)

            def after(res, err):
                if res is None or self.state != "browser":
                    GLib.timeout_add_seconds(POLL, tick)
                    return
                server, login_name, app_password = res
                self.user, self.password = login_name, app_password
                self.granted = (server, login_name, app_password)
                self._go("finding")
                self._signed_in()

            self._work(work, after)
            return False

        GLib.timeout_add_seconds(POLL, tick)

    def _signed_in(self):
        auth = (self.user, self.password)

        def work():
            f = discovery.Finder(lambda b: self._conn(b, auth), self.accepted)
            found = f.find(self.base, self.path_typed, self.domain)
            conn = self._conn(found["base"], auth)
            try:
                remote = dav.list_collections(conn, [found["caldav_home"], found["carddav_home"]])
            finally:
                conn.close()
            return found, remote

        def after(res, err):
            if isinstance(err, dav.Refused):
                if self.kind == "nextcloud" and self.granted:
                    self._end("failed", "The server refused the app password it gave.")
                    return
                self.password = None
                self._go("password", "The server refused the sign-in. Check the user name and the password.")
                return
            if err is not None:
                if not self._trouble(err):
                    self._go("address", "Something went wrong: %s." % _plain(err))
                return
            found, remote = res
            host = discovery.host_of(found["base"])
            if self.reconnect:
                self.accounts.reconnected(self.reconnect, self.password, self.pins.get(host), found)
                self.password = None
                self.granted = None
                self.account = self.reconnect
                self._go("done")
                return
            for aid in self.accounts.ids():
                a = self.accounts.get(aid)
                if a["base"] == found["base"] and a["user"] == self.user:
                    self.exists = aid
                    self._give_back()
                    self.password = None
                    self._end("exists", "This account is already there.")
                    return
            if not remote:
                self._go("address", "This account has no calendars or address books.")
                return
            self.found, self.remote = found, remote
            self.chosen = list(remote)
            dflt = {}
            for kind in ("event", "todo", "journal", "contact"):
                for c in remote:
                    if kind in c["kinds"] and not c["read_only"]:
                        dflt[kind] = c["remote"]
                        break
            self.defaults = dflt
            self._go("choose")

        self._work(work, after)

    # leaving
    def _give_back(self):
        """FR-038: an app password the server granted and the flow won't use goes back."""
        if self.granted and self.state != "done":
            server, user, pw = self.granted
            base = self.base
            self.granted = None
            threading.Thread(target=lambda: discovery.nextcloud_revoke(self._conn(base, (user, pw))),
                             daemon=True).start()

    def _end(self, state, words=""):
        self.gen += 1
        self._give_back()
        self.password = None
        self._go(state, words)

    def _vanished(self):
        if self.state not in ENDED and self.state != "adding":
            self._end("cancelled")

    def _idle_check(self):
        if self.state in ENDED:
            return False
        if self.state not in ("adding", "browser") and time.monotonic() - self.last_call > IDLE:
            self._end("cancelled")
            return False
        return True

    def _drop(self):
        if self.watch:
            Gio.bus_unwatch_name(self.watch)
            self.watch = 0
        self.exported.unregister()
        self.m.flows.pop(self.path, None)
        return False


class Flows:
    def __init__(self, daemon):
        self.d = daemon
        self.flows = {}
        self.n = 0

    def start(self, kind, sender, reconnect=None):
        if kind not in ("nextcloud", "other"):
            raise bus.Error("Invalid", "The kind is “nextcloud” or “other”.")
        self.n += 1
        f = Flow(self, self.n, kind, sender, reconnect)
        self.flows[f.path] = f
        return f.path


def _join(words):
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " or " + words[-1]


def _plain(err):
    if isinstance(err, bus.Error):
        return err.words.rstrip(".")
    return str(err).rstrip(".") or type(err).__name__
