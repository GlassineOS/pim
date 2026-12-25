# SPDX-License-Identifier: GPL-2.0-or-later
"""The account list, each account's status, when it syncs, and what Settings does to it
(pim spec 001 FR-020-FR-023, FR-040-FR-060)."""

import base64
import http.client
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

from gi.repository import GLib

from . import bus, dav, ical, paths, secrets
from .netwatch import NetWatch
from .store.manager import CALENDAR, CONTACTS, KINDS
from .sync import resolve

LOCAL_DEBOUNCE = paths.seconds("LOCAL_DEBOUNCE", 20)    # a local change goes out within 1 minute
LOCAL_MAX = paths.seconds("LOCAL_MAX", 60)
PERIOD = paths.seconds("PERIOD", 15 * 60)               # the server's changes, every 15 minutes
RETRY = paths.seconds("RETRY", 5 * 60)                  # after "can't reach"
STATUS_EVERY = paths.seconds("STATUS_EVERY", 5)         # FR-051
LOCKED_RETRY = paths.seconds("LOCKED_RETRY", 60)        # the secret storage not unlocked yet
RESTORE_WAIT_ANSWER = 90    # answer a restore queued behind a sync after this long, instead of leaving
                            # its call open past the caller's timeout (Settings allows its calls 120s):
                            # answered as accepted by then, it still lands when the sync ends

REASONS = {"too-large": "too large", "storage-full": "the server's storage is full",
           "kind-not-accepted": "this calendar doesn't take this kind of entry",
           "not-valid": "the server says they aren't valid", "refused": "the server refused them"}
NOTES = {"app-data": "This server doesn't keep app data, such as handwriting, so other devices syncing "
                     "with it won't get it.",
         "unlinked": "A calendar or address book was removed on the server; its entries stay on this device."}


def log(msg):
    print("glassine-pim: " + msg, file=sys.stderr, flush=True)


def ago(t, now=None):
    d = int((now or time.time()) - t)
    if d < 60:
        return "just now"
    if d < 3600:
        n = d // 60
        return "%d minute%s ago" % (n, "" if n == 1 else "s")
    if d < 86400:
        n = d // 3600
        return "%d hour%s ago" % (n, "" if n == 1 else "s")
    n = d // 86400
    return "%d day%s ago" % (n, "" if n == 1 else "s")


def plural(n, one, many):
    return one % n if n == 1 else many % n


class StoreClient:
    """HTTP to the store as the sync engine's user or the clients' user. Called in threads only:
    the account service's main loop must stay free to start the store."""

    def __init__(self, store, user="sync"):
        self.port = store.port
        self.auth = "Basic " + base64.b64encode(("%s:%s" % (user, store.passwords[user])).encode()).decode()

    def request(self, method, href, body=None, headers=None):
        """``href`` decoded, as pim keeps it (encoded here for the wire)."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        h = {"Authorization": self.auth}
        h.update(headers or {})
        try:
            c.request(method, dav.wire(href), body=body.encode() if isinstance(body, str) else body, headers=h)
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()


def mkcol_body(c):
    if c["type"] == "calendar":
        comps = "".join('<c:comp name="%s"/>' % k for k in
                        [{"event": "VEVENT", "todo": "VTODO", "journal": "VJOURNAL"}[x] for x in c["kinds"]])
        color = '<i:calendar-color>%s</i:calendar-color>' % _x(c["color"]) if c.get("color") else ""
        return ('<?xml version="1.0"?><c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" '
                'xmlns:i="http://apple.com/ns/ical/"><d:set><d:prop><d:displayname>%s</d:displayname>'
                '<c:supported-calendar-component-set>%s</c:supported-calendar-component-set>%s</d:prop></d:set>'
                '</c:mkcalendar>' % (_x(c["name"]), comps, color)), "MKCALENDAR"
    return ('<?xml version="1.0"?><d:mkcol xmlns:d="DAV:" xmlns:a="urn:ietf:params:xml:ns:carddav"><d:set><d:prop>'
            '<d:resourcetype><d:collection/><a:addressbook/></d:resourcetype><d:displayname>%s</d:displayname>'
            '</d:prop></d:set></d:mkcol>' % _x(c["name"])), "MKCOL"


def _x(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def rename_body(name):
    return ('<?xml version="1.0"?><d:propertyupdate xmlns:d="DAV:"><d:set><d:prop><d:displayname>%s'
            '</d:displayname></d:prop></d:set></d:propertyupdate>' % _x(name))


class Accounts:
    def __init__(self, daemon):
        self.d = daemon
        self.store = daemon.store
        self.state = paths.state_dir()
        self.path = os.path.join(self.state, "accounts.json")
        self.data = paths.read_json(self.path, {"order": [], "accounts": {}})
        self.running = {}       # id -> engine process
        self.rerun = set()
        self.restoring = set()  # ids a restore is writing to the store for, now
        self.pending_restores = {}   # id -> [entry]: restores queued behind a sync; an entry is
                                     # {"path", "done", "answered"} (answered once its caller is told)
        self.removing = set()   # ids being removed: no restore starts or queues for them
        self.removal_after_restore = {}   # id -> callable starting its removal job, once a restore
                                          # already writing has landed (its PUT before the DELETEs)
        self.progress = {}      # id -> (done, total)
        self.timers = {}        # id -> (source id, deadline)
        self.periodic = {}      # id -> source id
        self.status_sent = {}   # id -> monotonic time of the last StatusChanged
        self.status_pending = {}
        self.store.listeners.append(self._store_changed)
        self.net = NetWatch(self._network_up, self._woke)
        for aid in self.data["order"]:
            self._schedule_periodic(aid, 1.0)   # catch up on start (FR-041: changes made while logged out)
        GLib.timeout_add_seconds(3600, self._expire)
        self._expire()

    # persistence
    def save(self):
        paths.write_json(self.path, self.data)

    def get(self, aid):
        a = self.data["accounts"].get(aid)
        if a is None:
            raise bus.Error("NotFound", "There's no such account.")
        return a

    def ids(self):
        return list(self.data["order"])

    def journal_path(self, aid):
        return os.path.join(paths.ensure(os.path.join(self.state, "waiting")), aid + ".json")

    def journal(self, aid):
        return paths.read_json(self.journal_path(aid), [])

    def versions_dir(self, aid):
        return os.path.join(paths.data_dir(), "versions", aid)

    def status_dir(self, aid):
        return os.path.join(self.state, "sync", aid)

    def account_of(self, href):
        info = self.store.meta()["collections"].get(href, {})
        return info.get("account") or None

    # what apps read
    def describe(self, aid):
        a = self.get(aid)
        return {"id": aid, "kind": a["kind"], "name": a["name"], "server": a["base"], "host": a["host"],
                "user": a["user"], "paused": a.get("paused", False),
                "collections": [l["local"] for l in a["links"]],
                "remote_collections": [dict(c, linked=any(l["remote"] == c["remote"] for l in a["links"]))
                                       for c in a.get("remote_collections", [])],
                "status": self.status(aid)}

    def status(self, aid):
        a = self.get(aid)
        last = a.get("last", {})
        waiting = len(self.journal(aid))
        refused = last.get("refused", [])
        conflicts = last.get("conflicts", 0)
        s = {"waiting": waiting, "refused": len(refused), "conflicts": conflicts,
             "last_sync": last.get("synced", 0), "notes": list(a.get("notes", []))}
        if a.get("xdrop"):
            s["notes"].insert(0, NOTES["app-data"])
        sticky = a.get("sticky")
        if sticky == "sign-in":
            st, words, action = "sign-in", "Sign in again", "sign-in"
        elif sticky == "certificate":
            st, words, action = "certificate", "The server's certificate changed", "trust"
        elif a.get("paused"):
            st, words, action = "paused", "Paused", "resume"
        elif aid in self.running:
            done, total = self.progress.get(aid, (0, 0))
            st, action = "syncing", ""
            words = "Syncing… %d of %d" % (done, total) if total and not last.get("synced") else "Syncing…"
            s.update(progress_done=done, progress_total=total)
        elif not self.net.online:
            st, action = "waiting", ""
            words = "Offline: " + (plural(waiting, "%d change waiting", "%d changes waiting") if waiting
                                   else "nothing waiting")
        elif last.get("outcome") == "unreachable":
            st, words, action = "unreachable", "Can't reach %s. Trying again later." % a["host"], "sync-now"
        elif last.get("outcome") == "error":
            st, words, action = "unreachable", "Syncing with %s didn't work. Trying again later." % a["host"], "sync-now"
        elif conflicts:
            st, action = "conflict", "show-versions"
            words = plural(conflicts, "%d entry was changed in two places", "%d entries were changed in two places")
        elif refused:
            reasons = {r["reason"] for r in refused}
            why = REASONS[reasons.pop()] if len(reasons) == 1 else "for several reasons"
            st, action = "not-kept", "show-refused"
            words = plural(len(refused), "%d entry wasn't accepted: ", "%d entries weren't accepted: ") + why
        elif last.get("synced"):
            st, words, action = "synced", "Synced " + ago(last["synced"]), "sync-now"
        else:
            st, words, action = "synced", "Not synced yet", "sync-now"
        s.update(state=st, words=words, action=action)
        return s

    def status_changed(self, aid, throttle=False):
        if aid not in self.data["accounts"]:
            return
        now = time.monotonic()
        if throttle:
            last = self.status_sent.get(aid, 0)
            if now - last < STATUS_EVERY:
                if aid not in self.status_pending:
                    self.status_pending[aid] = GLib.timeout_add(int((STATUS_EVERY - (now - last)) * 1000) + 10,
                                                                self._status_later, aid)
                return
        self.status_sent[aid] = now
        self.d.emit("accounts", "StatusChanged", "sa{sv}", aid, bus.dictv(self.status(aid)))

    def _status_later(self, aid):
        self.status_pending.pop(aid, None)
        self.status_changed(aid)
        return False

    def list_changed(self):
        self.d.emit("accounts", "AccountsChanged", "")

    # waiting changes (FR-042): every client change to a linked collection, in order
    def _store_changed(self, ev):
        if ev.get("user") == "sync":
            if ev.get("note") == "kept-x":
                aid = self.account_of(ev["collection"])
                if aid and not self.data["accounts"][aid].get("xdrop"):
                    self.data["accounts"][aid]["xdrop"] = True
                    self.save()
                    self.status_changed(aid)
            return
        aid = self.account_of(ev["collection"])
        if ev.get("method") == "MOVE":
            for coll, item in ((ev["collection"], ev["item"]), (ev.get("to_collection"), ev.get("to_item"))):
                a2 = self.account_of(coll) if coll else None
                if a2 and item:
                    self._wait(a2, coll, item, "DELETE" if coll == ev["collection"] else "PUT")
            return
        if not aid:
            return
        if not ev["item"]:
            if ev["method"] == "DELETE":
                self._unlink_local(aid, ev["collection"])
            return
        self._wait(aid, ev["collection"], ev["item"], ev["method"])

    def _wait(self, aid, coll, item, method):
        j = [e for e in self.journal(aid) if e["item"] != item]
        j.append({"collection": coll, "item": item, "time": time.time(), "method": method})
        paths.write_json(self.journal_path(aid), j)
        self.schedule_local(aid)
        self.status_changed(aid, throttle=True)

    # scheduling (FR-041)
    def can_sync(self, aid):
        a = self.data["accounts"].get(aid)
        return a is not None and not a.get("paused") and not a.get("sticky") and self.net.online

    def schedule_local(self, aid):
        now = time.monotonic()
        cur = self.timers.get(aid)
        deadline = cur[1] if cur else now + LOCAL_MAX
        when = min(now + LOCAL_DEBOUNCE, deadline)
        if cur:
            GLib.source_remove(cur[0])
        self.timers[aid] = (GLib.timeout_add(max(1, int((when - now) * 1000)), self._timer, aid), deadline)

    def _timer(self, aid):
        self.timers.pop(aid, None)
        self.sync(aid)
        return False

    def _schedule_periodic(self, aid, delay=None):
        old = self.periodic.pop(aid, None)
        if old:
            GLib.source_remove(old)
        self.periodic[aid] = GLib.timeout_add(int((PERIOD if delay is None else delay) * 1000), self._periodic, aid)

    def _periodic(self, aid):
        self.periodic.pop(aid, None)
        self.sync(aid)
        return False

    def _network_up(self):
        for aid in self.ids():
            self.sync(aid)
            self.status_changed(aid)

    def _woke(self):
        for aid in self.ids():
            self.sync(aid)

    def sync_all(self):
        for aid in self.ids():
            self.sync(aid)

    def sync(self, aid):
        if aid not in self.data["accounts"]:
            return
        if aid in self.running:
            self.rerun.add(aid)
            return
        if aid in self.removing:
            return
        if aid in self.restoring or self.pending_restores.get(aid):
            # a restore is putting its version into the store: sync after it, not during.
            # A sync that reads the item in between would undo the restore by putting back
            # the version it read on its side (issue #8, as a restore during a sync is undone).
            self.rerun.add(aid)
            return
        if not self.can_sync(aid):
            if aid in self.data["accounts"] and not self.net.online:
                self.status_changed(aid)
            return
        a = self.data["accounts"][aid]
        try:
            secret = secrets.lookup(secrets.ACCOUNT, {"account": aid})
        except secrets.Unavailable:
            # the secret storage isn't unlocked (yet): the store works, syncing tries again soon
            self._schedule_periodic(aid, LOCKED_RETRY)
            return
        if not secret:
            # the secret storage has no secret for it: only signing in again helps
            a["sticky"] = "sign-in"
            self.save()
            self.status_changed(aid)
            return
        t = self.timers.pop(aid, None)
        if t:
            GLib.source_remove(t[0])
        job = {"account": {k: a.get(k) for k in ("base", "user", "pin", "caldav_home", "carddav_home", "principal")},
               "secret": secret, "store": {"port": self.store.port, "password": self.store.passwords["sync"]},
               "status_dir": paths.ensure(self.status_dir(aid)), "versions_dir": self.versions_dir(aid),
               "run_dir": os.path.join(paths.runtime_dir(), "sync"),
               # a collection the person emptied here may empty the server's (pimsync's on_empty)
               "empty_ok": sorted({e["collection"] for e in self.journal(aid) if e.get("method") == "DELETE"})}
        job["account"]["links"] = [dict(l) for l in a["links"]]
        self.store.spawn()      # the engine connects to the store; start it from here, not blocked
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(p for p in [os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                        env.get("PYTHONPATH", "")] if p)
        logf = open(os.path.join(self.state, "sync.log"), "ab")
        p = subprocess.Popen([sys.executable, "-m", "glassine_pim.sync.engine"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=logf, env=env)
        logf.close()
        started = time.time()
        journal_before = {e["item"]: e["time"] for e in self.journal(aid)}
        p.stdin.write(json.dumps(job).encode())
        p.stdin.close()
        self.running[aid] = p
        self.progress[aid] = (0, 0)
        self.status_changed(aid)
        buf = [b""]
        result = {}

        def readable(fd, cond):
            data = os.read(fd, 65536) if cond & GLib.IO_IN else b""
            if not data:
                return False
            buf[0] += data
            while b"\n" in buf[0]:
                line, buf[0] = buf[0].split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "progress" in msg:
                    self.progress[aid] = tuple(msg["progress"])
                    self.status_changed(aid, throttle=True)
                elif "result" in msg:
                    result.update(msg["result"])
            return True

        GLib.io_add_watch(p.stdout.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP, readable)

        def ended(pid, status):
            try:
                rest = p.stdout.read()
            except (OSError, ValueError):
                rest = b""
            if rest:
                readable(p.stdout.fileno(), GLib.IO_IN) if False else None
                for line in rest.split(b"\n"):
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if "result" in msg:
                        result.update(msg["result"])
            p.stdout.close()
            self.running.pop(aid, None)
            self.progress.pop(aid, None)
            self._finished(aid, result or {"outcome": "error"}, started, journal_before)

        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, p.pid, ended)

    def _finished(self, aid, r, started, journal_before):
        a = self.data["accounts"].get(aid)
        if a is None:
            self._fail_restores(aid)
            return
        if aid in self.removing:
            # the account is going away (remove() terminated this sync and is running its job):
            # start no queued restore -- its PUT would race the removal's DELETEs -- and schedule
            # nothing for an account that is leaving
            self._fail_restores(aid)
            return
        outcome = r.get("outcome", "error")
        last = {"outcome": outcome, "time": time.time()}
        prev = a.get("last", {})
        a["notes"] = []
        if outcome == "ok":
            last.update(synced=time.time(), conflicts=r.get("conflicts", 0), refused=r.get("refused", []))
            if r.get("xdrop"):
                a["xdrop"] = True
            # what waited and went out: off the list (changes made during the run stay)
            j = [e for e in self.journal(aid) if not (e["item"] in journal_before
                                                      and e["time"] <= journal_before[e["item"]])]
            paths.write_json(self.journal_path(aid), j)
            for l in a["links"]:
                l["synced"] = True
            if "remote_collections" in r:
                a["remote_collections"] = r["remote_collections"]
            self._apply_remote(aid, r)
        else:
            last["synced"] = prev.get("synced", 0)
            last["refused"] = prev.get("refused", [])
            if outcome == "sign-in":
                a["sticky"] = "sign-in"
            elif outcome == "certificate":
                a["sticky"] = "certificate"
        a["last"] = last
        if outcome != "ok":
            log("account %s: sync ended %s%s" % (aid, outcome, ": " + r["detail"] if r.get("detail") else ""))
        self.save()
        self.status_changed(aid)
        if self._start_next_restore(aid):
            # a restore queued behind this sync runs now. A sync asked for during it stays
            # marked in rerun for the restore's end; the periodic timer is kept as below.
            self._schedule_periodic(aid, RETRY if outcome in ("unreachable", "error") else None)
            if self.journal(aid) and outcome == "ok":
                self.schedule_local(aid)
            return
        if aid in self.rerun:
            self.rerun.discard(aid)
            GLib.idle_add(lambda: (self.sync(aid), False)[1])
        else:
            self._schedule_periodic(aid, RETRY if outcome in ("unreachable", "error") else None)
            if self.journal(aid) and outcome == "ok":
                self.schedule_local(aid)

    def _apply_remote(self, aid, r):
        """FR-047: removed on the server -> unlinked (kept here); renamed -> renamed here."""
        a = self.data["accounts"][aid]
        removed = set(r.get("removed", []))
        if removed:
            a["links"] = [l for l in a["links"] if l["local"] not in removed]
            m = self.store.meta()
            for href in removed:
                m["collections"].pop(href, None)
            self.store.save_meta(m)
            a["notes"].append(NOTES["unlinked"])
            self.store.collections_changed()
            self.list_changed()
        renamed = r.get("renamed", {})
        for l in a["links"]:
            if l["local"] in renamed:
                l["name"] = renamed[l["local"]]
        if renamed:
            self.d.run_store_job(lambda: [StoreClient(self.store).request("PROPPATCH", href, rename_body(n),
                                                                          {"Content-Type": "application/xml"})
                                          for href, n in renamed.items()], lambda res, err: None)
        # read-only follows the server (FR-012)
        by = {c["remote"]: c for c in r.get("remote_collections", [])}
        m = self.store.meta()
        changed = False
        for l in a["links"]:
            c = by.get(l["remote"])
            if c and bool(m["collections"].get(l["local"], {}).get("read_only")) != c["read_only"]:
                m["collections"].setdefault(l["local"], {})["read_only"] = c["read_only"]
                changed = True
        if changed:
            self.store.save_meta(m)
            self.store.collections_changed()

    def _unlink_local(self, aid, href):
        a = self.data["accounts"][aid]
        a["links"] = [l for l in a["links"] if l["local"] != href]
        m = self.store.meta()
        m["collections"].pop(href, None)
        self.store.save_meta(m)
        self.save()
        self.list_changed()

    def _expire(self):
        for aid in self.ids():
            resolve.expire(self.versions_dir(aid))
        return True

    # adding (FR-037), from the flow
    def add(self, rec, secret, chosen, defaults, copy, done):
        """``chosen``: remote collections to link; ``defaults``: kind -> remote href; ``done(aid, error)``."""
        aid = uuid.uuid4().hex[:12]
        links = []
        used = {c["href"] for c in self.store.collections()}
        for c in chosen:
            slug = _slug(c["name"]) or "collection"
            href = "/me/%s-%s/" % (slug, aid[:6])
            n = 2
            while href in used:
                href = "/me/%s-%s-%d/" % (slug, aid[:6], n)
                n += 1
            used.add(href)
            links.append({"local": href, "remote": c["remote"], "type": c["type"], "name": c["name"],
                          "kinds": c["kinds"]})

        def job():
            sc = StoreClient(self.store)
            made = []
            for l, c in zip(links, chosen):
                body, method = mkcol_body(c)
                st, _, _ = sc.request(method, l["local"], body, {"Content-Type": "application/xml"})
                if st not in (200, 201):
                    for h in made:
                        sc.request("DELETE", h)
                    raise RuntimeError("the store didn't make the collection (%d)" % st)
                made.append(l["local"])
            return made

        def after(res, err):
            if err:
                done(None, err)
                return
            try:
                secrets.store(secrets.ACCOUNT, {"account": aid}, "Calendar and contacts account %s" % rec["name"],
                              secret)
            except secrets.Unavailable as e:
                self.d.run_store_job(lambda: [StoreClient(self.store).request("DELETE", l["local"]) for l in links],
                                     lambda r, e2: None)
                done(None, e)
                return
            m = self.store.meta()
            for l, c in zip(links, chosen):
                m["collections"][l["local"]] = {"account": aid, "read_only": c["read_only"], "remote": c["remote"]}
            by_remote = {l["remote"]: l["local"] for l in links}
            for kind, remote in (defaults or {}).items():
                if remote in by_remote:
                    m["defaults"][kind] = by_remote[remote]
            self.store.save_meta(m)
            a = dict(rec, links=links, paused=False, last={})
            self.data["accounts"][aid] = a
            self.data["order"].append(aid)
            self.save()
            self.store.collections_changed()
            self.d.emit("store", "DefaultsChanged", "a{ss}", self.store.defaults())
            self.list_changed()
            if copy:
                self._copy_existing(aid, lambda: self.sync(aid))
            else:
                self.sync(aid)
            done(aid, None)

        self.d.run_store_job(job, after)

    def copy_count(self, kinds_to):
        """How many items on-this-device collections hold of the kinds that would get copied."""
        n = 0
        for c in self.store.collections():
            if c["on_this_device"] or not c["account"]:
                if c["href"] in (CALENDAR, CONTACTS) and any(k in kinds_to for k in c["kinds"]):
                    n += c["count"]
        return n

    def _copy_existing(self, aid, then):
        """FR-036: copy the on-this-device items into the account's default collections."""
        m = self.store.meta()
        targets = {k: h for k, h in m["defaults"].items() if m["collections"].get(h, {}).get("account") == aid}

        def job():
            sc = StoreClient(self.store, "me")
            copied = 0
            for src, typ in ((CALENDAR, "calendar"), (CONTACTS, "addressbook")):
                for href, text in _all_items(sc, src, typ):
                    try:
                        kind = ical.KIND_NAMES.get(ical.info(text)["kind"])
                    except ValueError:
                        continue
                    dest = targets.get(kind)
                    if not dest:
                        continue
                    name = href.rstrip("/").rsplit("/", 1)[-1]
                    st, _, _ = sc.request("PUT", dest + name, text, {"If-None-Match": "*", "Content-Type":
                                          "text/calendar" if typ == "calendar" else "text/vcard"})
                    if st in (201, 204):
                        copied += 1
            return copied

        self.d.run_store_job(job, lambda res, err: then())

    def reconnected(self, aid, secret, pin, found):
        """Sign in again / trust a new certificate (the flow's reconnect run)."""
        a = self.get(aid)
        secrets.store(secrets.ACCOUNT, {"account": aid}, "Calendar and contacts account %s" % a["name"], secret)
        a["pin"] = pin
        for k in ("principal", "caldav_home", "carddav_home"):
            a[k] = found.get(k) or a.get(k)
        a.pop("sticky", None)
        self.save()
        self.status_changed(aid)
        self.sync(aid)

    # Settings' operations
    def rename(self, aid, name):
        a = self.get(aid)
        name = name.strip()
        if not name:
            raise bus.Error("Invalid", "The name can't be empty.")
        a["name"] = name
        self.save()
        self.list_changed()

    def set_paused(self, aid, paused):
        a = self.get(aid)
        a["paused"] = bool(paused)
        self.save()
        self.list_changed()
        self.status_changed(aid)
        if not paused:
            self.sync(aid)        # FR-048: resuming syncs at once

    def sync_now(self, aid):
        self.get(aid)
        self.sync(aid)

    def set_default(self, kind, href):
        if kind not in KINDS:
            raise bus.Error("Invalid", "There's no such kind of entry.")
        c = self.store.collection(href)
        if c is None or kind not in c["kinds"]:
            raise bus.Error("Invalid", "That collection doesn't take this kind of entry.")
        if c.get("read_only"):
            raise bus.Error("Invalid", "That collection can't be changed, so nothing new can go to it.")
        m = self.store.meta()
        m["defaults"][kind] = href
        self.store.save_meta(m)
        self.d.emit("store", "DefaultsChanged", "a{ss}", self.store.defaults())
        for mod in self.d.modules:
            getattr(mod, "sync_defaults", lambda: None)()

    def removal_info(self, aid):
        self.get(aid)
        return {"waiting": len(self.journal(aid)), "collections": len(self.get(aid)["links"])}

    def remove(self, aid, keep, done):
        """FR-055/FR-056. Never touches the server."""
        a = self.get(aid)
        self.removing.add(aid)
        # answered here, on the main loop, not in after(): the terminated sync's _finished can run
        # before after(), and must find no queued restore to promote into a PUT racing the DELETEs
        self._fail_restores(aid)
        if aid in self.running:
            self.running[aid].terminate()
        hrefs = [l["local"] for l in a["links"]]

        def job():
            if not keep:
                sc = StoreClient(self.store)
                for h in hrefs:
                    sc.request("DELETE", h)
            return True

        def after(res, err):
            m = self.store.meta()
            for h in hrefs:
                m["collections"].pop(h, None)
            for kind, h in list(m["defaults"].items()):
                if h in hrefs and not keep:
                    m["defaults"][kind] = CONTACTS if kind == "contact" else CALENDAR
            self.store.save_meta(m)
            try:
                secrets.clear(secrets.ACCOUNT, {"account": aid})
            except secrets.Unavailable:
                pass
            for d in (self.versions_dir(aid), self.status_dir(aid)):
                shutil.rmtree(d, ignore_errors=True)
            try:
                os.unlink(self.journal_path(aid))
            except FileNotFoundError:
                pass
            for tbl in (self.timers,):
                t = tbl.pop(aid, None)
                if t:
                    GLib.source_remove(t[0])
            t = self.periodic.pop(aid, None)
            if t:
                GLib.source_remove(t)
            self._fail_restores(aid)
            self.removing.discard(aid)
            self.removal_after_restore.pop(aid, None)
            self.data["accounts"].pop(aid, None)
            self.data["order"] = [x for x in self.data["order"] if x != aid]
            self.save()
            self.store.collections_changed()
            self.d.emit("store", "DefaultsChanged", "a{ss}", self.store.defaults())
            for mod in self.d.modules:
                getattr(mod, "sync_defaults", lambda: None)()
            self.list_changed()
            done(err)

        def start():
            self.d.run_store_job(job, after)

        if aid in self.restoring:
            # a restore is writing now: the removal's DELETEs wait until it has landed, instead
            # of racing its PUT in another store thread (_restore_done starts this)
            self.removal_after_restore[aid] = start
        else:
            start()

    def set_collection(self, aid, remote, on, keep, done):
        """Settings turns one of the account's collections on or off (shell 014 FR-021)."""
        a = self.get(aid)
        link = next((l for l in a["links"] if l["remote"] == remote), None)
        if on:
            if link:
                done(None)
                return
            c = next((c for c in a.get("remote_collections", []) if c["remote"] == remote), None)
            if c is None:
                raise bus.Error("NotFound", "There's no such calendar or address book on the server.")
            href = "/me/%s-%s/" % (_slug(c["name"]) or "collection", uuid.uuid4().hex[:6])

            def job():
                body, method = mkcol_body(c)
                st, _, _ = StoreClient(self.store).request(method, href, body, {"Content-Type": "application/xml"})
                if st not in (200, 201):
                    raise RuntimeError("the store didn't make the collection (%d)" % st)

            def after(res, err):
                if not err:
                    a["links"].append({"local": href, "remote": remote, "type": c["type"], "name": c["name"],
                                       "kinds": c["kinds"]})
                    m = self.store.meta()
                    m["collections"][href] = {"account": aid, "read_only": c["read_only"], "remote": remote}
                    self.store.save_meta(m)
                    self.save()
                    self.store.collections_changed()
                    self.list_changed()
                    self.sync(aid)
                done(err)

            self.d.run_store_job(job, after)
            return
        if not link:
            done(None)
            return
        href = link["local"]

        def job_off():
            if not keep:
                StoreClient(self.store).request("DELETE", href)

        def after_off(res, err):
            a["links"] = [l for l in a["links"] if l["local"] != href]
            m = self.store.meta()
            m["collections"].pop(href, None)
            for kind, h in list(m["defaults"].items()):
                if h == href and not keep:
                    m["defaults"][kind] = CONTACTS if kind == "contact" else CALENDAR
            self.store.save_meta(m)
            self.save()
            self.store.collections_changed()
            self.list_changed()
            done(err)

        self.d.run_store_job(job_off, after_off)

    def list_replaced(self, aid):
        self.get(aid)
        out = []
        d = self.versions_dir(aid)
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            rec = paths.read_json(os.path.join(d, n), None)
            if rec:
                out.append(rec)
        return out

    def restore(self, aid, vid, done):
        """Bring back a replaced version (FR-044): it becomes the item again, and the version it
        replaces is kept in its turn. It goes out as a local change.

        While a sync of this account is running the restore waits behind it (and behind a
        restore already writing): the running sync read the item before the restore, and left
        to itself it would put the version it read back over the restored one -- seen as a
        change in two places, settled by the items' own times, so the restored version lost
        (issue #8). Queued, it is written after that sync is over and goes out in the next."""
        self.get(aid)
        if aid in self.removing:
            raise bus.Error("NotFound", "There's no such account.")
        path = os.path.join(self.versions_dir(aid), os.path.basename(vid) + ".json")
        if paths.read_json(path, None) is None:
            raise bus.Error("NotFound", "That version isn't kept any more.")
        if aid in self.running or aid in self.restoring or self.pending_restores.get(aid):
            entry = {"path": path, "done": done, "answered": False}
            self.pending_restores.setdefault(aid, []).append(entry)
            # a sync has no known end: if this waits long, answer it as accepted (the version is
            # queued and will land when the sync ends) rather than leaving the call open past its
            # caller's timeout, where it would be reported failed and retried -- duplicating it
            GLib.timeout_add(RESTORE_WAIT_ANSWER * 1000, self._answer_queued_restore, aid, entry)
            return
        self._start_restore(aid, path, done)

    def _start_restore(self, aid, path, done):
        """Write one version back into the store (in a store job); ``done(err)`` on the main loop."""
        self.restoring.add(aid)

        def job():
            rec = paths.read_json(path, None)
            if rec is None:
                raise bus.Error("NotFound", "That version isn't kept any more.")
            typ = "calendar" if "VCALENDAR" in rec["text"] else "addressbook"
            sc = StoreClient(self.store, "me")
            href, current = _find_uid(sc, rec["collection"], rec["uid"], typ)
            if href is None:
                href = rec["collection"] + _safe_name(rec["uid"]) + (".ics" if typ == "calendar" else ".vcf")
            if current is not None:
                resolve.save_version(self.versions_dir(aid), rec["collection"], current, "device", "replaced by a restore")
            st, _, _ = sc.request("PUT", href, rec["text"], {"Content-Type": "text/calendar" if typ == "calendar"
                                                             else "text/vcard"})
            if st not in (201, 204):
                raise RuntimeError("the store didn't take it (%d)" % st)
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            return href

        self.d.run_store_job(job, lambda res, err: self._restore_done(aid, done, err))

    def _start_next_restore(self, aid):
        """Start the oldest restore queued for this account, if none is writing. True if one started."""
        if aid in self.restoring or aid in self.removing or aid not in self.data["accounts"]:
            return False
        q = self.pending_restores.get(aid)
        if not q:
            return False
        entry = q.pop(0)
        if not q:
            self.pending_restores.pop(aid, None)
        self._start_restore(aid, entry["path"], lambda err, e=entry: self._answer_restore(e, err))
        return True

    def _answer_restore(self, entry, err):
        """Tell a queued restore's caller once. True if this told it. A caller already answered as
        accepted (below) is not told twice; its later failure is logged instead."""
        if entry["answered"]:
            if err:
                log("a queued restore didn't happen (%s)" % err)
            return False
        entry["answered"] = True
        try:
            entry["done"](err)
        except Exception as e:  # noqa: BLE001 -- the queue behind it still moves
            log("answering a restore to its caller failed (%s)" % e)
        return True

    def _answer_queued_restore(self, aid, entry):
        """RESTORE_WAIT_ANSWER after queueing, still queued: answer it as accepted, so its call is
        not left open past the caller's timeout. The restore itself is untouched: it lands when
        the sync ahead of it ends and the queue reaches it."""
        if any(e is entry for e in self.pending_restores.get(aid, [])):
            self._answer_restore(entry, None)
        return False

    def _restore_done(self, aid, done, err):
        self.restoring.discard(aid)
        try:
            done(err)
        except Exception as e:  # noqa: BLE001 -- answering must not stall the queue, a queued
            # restore or a removal waiting behind this one (it used to escape into the idle callback)
            log("account %s: answering a restore to its caller failed (%s)" % (aid, e))
        finally:
            # even if answering that call failed, whatever waits behind it still moves
            if aid in self.removing:
                self._fail_restores(aid)
                start = self.removal_after_restore.pop(aid, None)
                if start:
                    start()
            elif aid not in self.data["accounts"]:
                self._fail_restores(aid)
            elif self._start_next_restore(aid):
                pass
            elif aid in self.rerun:
                # a sync was asked for while the restore was writing: now, after it
                self.rerun.discard(aid)
                GLib.idle_add(lambda: (self.sync(aid), False)[1])

    def _fail_restores(self, aid):
        """Restores still queued for an account that is gone: answer them, don't leave them hanging."""
        for entry in self.pending_restores.pop(aid, []):
            self._answer_restore(entry, bus.Error("NotFound", "There's no such account."))

    def list_refused(self, aid):
        out = []
        a = self.get(aid)
        by_remote = {l["remote"]: l for l in a["links"]}
        for r in a.get("last", {}).get("refused", []):
            coll = next((l for rem, l in by_remote.items() if r["href"].startswith(rem)), None)
            out.append({"title": r.get("title", ""), "uid": r.get("uid", ""), "reason": r["reason"],
                        "words": REASONS.get(r["reason"], REASONS["refused"]),
                        "collection": coll["local"] if coll else "", "collection_name": coll["name"] if coll else ""})
        return out

    def list_waiting(self, aid):
        self.get(aid)
        return [{"collection": e["collection"], "item": e["item"], "time": int(e["time"])} for e in self.journal(aid)]

    # import (FR-060)
    def inspect_import(self, path):
        text = _read_file(path)
        items = ical.split_file(text)
        kinds = sorted({ical.KIND_NAMES[k] for _, k, _ in items if k in ical.KIND_NAMES})
        return {"kinds": kinds, "count": len(items)}

    def import_file(self, path, href, done):
        text = _read_file(path)
        items = ical.split_file(text)
        if not items:
            raise bus.Error("Invalid", "The file holds no entries.")
        c = self.store.collection(href)
        if c is None:
            raise bus.Error("NotFound", "There's no such collection.")
        for _, k, _ in items:
            if ical.KIND_NAMES.get(k) not in c["kinds"]:
                raise bus.Error("Invalid", "%s doesn't take what's in this file." % c["name"])
        if c["read_only"]:
            raise bus.Error("Invalid", "%s is read-only." % c["name"])
        typ = c["type"]

        def job():
            sc = StoreClient(self.store, "me")
            added = existing = 0
            for uid, kind, item in items:
                if not uid:
                    raise ValueError("an entry without an identity (UID)")
                h, _ = _find_uid(sc, href, uid, typ)
                if h is not None:
                    existing += 1
                    continue
                st, _, _ = sc.request("PUT", href + _safe_name(uid) + (".ics" if typ == "calendar" else ".vcf"), item,
                                      {"If-None-Match": "*", "Content-Type": "text/calendar" if typ == "calendar"
                                       else "text/vcard"})
                if st in (201, 204):
                    added += 1
                elif st in (409, 412):
                    existing += 1
                else:
                    raise RuntimeError("the store didn't take an entry (%d)" % st)
            return added, existing

        self.d.run_store_job(job, done)


def _read_file(path):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        raise bus.Error("Invalid", "The file can't be read: %s." % e.strerror) from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise bus.Error("Invalid", "The file isn't an iCalendar or vCard file (not UTF-8 text).") from None
    try:
        ical.split_file(text)
    except ValueError as e:
        raise bus.Error("Invalid", "The file isn't an iCalendar or vCard file (%s)." % e) from None
    return text


def _slug(name):
    out = "".join(ch.lower() if ch.isascii() and ch.isalnum() else "-" for ch in name).strip("-")
    while "--" in out:
        out = out.replace("--", "-")
    return out[:40]


def _safe_name(uid):
    return urllib.parse.quote(uid, safe="").replace("%", "_") or uuid.uuid4().hex


_QUERY = {
    "calendar": ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                 '<d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR">%s</c:comp-filter>'
                 '</c:filter></c:calendar-query>'),
    "addressbook": ('<?xml version="1.0"?><a:addressbook-query xmlns:d="DAV:" xmlns:a="urn:ietf:params:xml:ns:carddav">'
                    '<d:prop><a:address-data/></d:prop>%s</a:addressbook-query>'),
}


def _all_items(sc, href, typ):
    from . import dav
    st, _, body = sc.request("REPORT", href, _QUERY[typ] % "", {"Depth": "1", "Content-Type": "application/xml"})
    if st != 207:
        return []
    out = []
    for h, props in dav.multistatus(body).items():
        el = props.get("{%s}calendar-data" % dav.NS["c"])
        if el is None:
            el = props.get("{%s}address-data" % dav.NS["a"])
        if el is not None and el.text:
            out.append((h, el.text))
    return out


def _find_uid(sc, href, uid, typ):
    """(item href, text) of the item with this UID in the collection, or (None, None)."""
    for h, text in _all_items(sc, href, typ):
        try:
            if ical.info(text)["uid"] == uid:
                return h, text
        except ValueError:
            continue
    return None, None
