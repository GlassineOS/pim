# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-pim-sync: one sync run of one account, the sync engine of pim spec 001.

pimsync does the syncing (the item mapping, the three-way comparison, its status database,
only changed items moving). Around it, this program: reaches the store and the server through
transport.py (which adds the sign-ins and watches every answer), looks at the server's
collections first (FR-047), keeps pimsync from emptying a side by mistake, runs pimsync's
conflict resolution with resolve.py (FR-044), and reports one result as JSON on stdout.

Input on stdin (JSON): account, secret, store {port, password}, status_dir, versions_dir,
run_dir, empty_ok (local collections the person emptied)."""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid

from .. import dav, ical, paths
from . import transport

PIMSYNC = os.environ.get("GLASSINE_PIM_PIMSYNC", "pimsync")
RUN_TIMEOUT = paths.seconds("SYNC_TIMEOUT", 1800)
RESOLVE_TIMEOUT = paths.seconds("RESOLVE_TIMEOUT", 300)
STOP_GRACE = 2          # a refused sign-in ends the run: what is on its way may finish this long


def emit(**kw):
    sys.stdout.write(json.dumps(kw) + "\n")
    sys.stdout.flush()


def refusal_reason(status, body):
    text = body.decode("utf-8", "replace") if body else ""
    if status == 413 or "max-resource-size" in text:
        return "too-large"
    if status == 507 or "quota" in text.lower():
        return "storage-full"
    if "supported-calendar-component" in text or "supported-address-data" in text or status == 415:
        return "kind-not-accepted"
    if "valid-calendar-data" in text or "valid-address-data" in text:
        return "not-valid"
    return "refused"


class Run:
    def __init__(self, job):
        self.job = job
        a = job["account"]
        self.a = a
        self.lock = threading.Lock()
        self.signin = False
        self.certificate = False
        self.proc = None        # the pimsync that is running
        self.unreachable = None
        self.refused = {}       # remote href (decoded, as the links keep it) -> {...}
        self.count_failed = None  # why a collection couldn't be counted
        self.xdrop = False
        self.done = 0
        self.total = 0
        self.last_progress = 0.0
        self.run_dir = paths.ensure(job["run_dir"])
        tag = uuid.uuid4().hex[:8]
        self.local_sock = os.path.join(self.run_dir, "local-%s.sock" % tag)
        self.remote_sock = os.path.join(self.run_dir, "remote-%s.sock" % tag)

    def _stop_soon(self):
        """Ends the running pimsync (the lock is held): it asks a server that refuses the sign-in
        again every second, without end, and nothing more can come of this run."""
        p, self.proc = self.proc, None
        if p is not None:
            t = threading.Timer(STOP_GRACE, p.terminate)
            t.daemon = True
            t.start()

    # what the transport sees
    def failed(self, e):
        with self.lock:
            if isinstance(e, (dav.Untrusted, dav.CertificateChanged)):
                self.certificate = True
                self._stop_soon()
            else:
                self.unreachable = str(e) or "unreachable"

    def observe_remote(self, method, path, st, h, req, resp):
        # ``path`` as pimsync sent it, on the wire; pim keeps hrefs decoded
        href = dav.unwire(path)
        with self.lock:
            if st == 401:
                self.signin = True
                self._stop_soon()
            elif method in ("PROPFIND", "REPORT") and st not in (207, 404) and \
                    "xml" not in h.get("content-type", "").lower():
                # a captive portal or anything else that isn't a calendar server (a DAV error
                # on one request comes as XML and stays that request's)
                self.unreachable = "not a calendar server's answer (%d)" % st
            elif method == "PUT":
                if 200 <= st < 300:
                    self.refused.pop(href, None)
                    self._progress()
                    if "etag" not in h and req and b"\nX-" in req:
                        threading.Thread(target=self._check_kept, args=(path, req), daemon=True).start()
                elif st not in (401, 412):
                    info = {}
                    try:
                        info = ical.info(req.decode("utf-8", "replace"))
                    except ValueError:
                        pass
                    self.refused[href] = {"href": href, "reason": refusal_reason(st, resp), "uid": info.get("uid") or "",
                                          "title": _title(req)}
            elif method == "DELETE" and 200 <= st < 300:
                self._progress()

    def observe_local(self, method, path, st, h, req, resp):
        if method == "PUT" and st == 413:
            # too large for the store: it stays on the server, and the account says so
            local = dav.unwire(path)
            link = next((l for l in self.a["links"] if local.startswith(l["local"])), None)
            href = (link["remote"] if link else "") + local.rsplit("/", 1)[-1]
            with self.lock:
                self.refused[href] = {"href": href, "reason": "too-large", "uid": _uid(req), "title": _title_head(req)}
            return
        if method in ("PUT", "DELETE") and 200 <= st < 300:
            with self.lock:
                self._progress()

    def _progress(self):
        self.done += 1
        now = time.monotonic()
        if self.total and now - self.last_progress >= 1:
            self.last_progress = now
            emit(progress=[min(self.done, self.total), self.total])

    def _check_kept(self, path, sent):
        """FR-045: the server answered a PUT without an ETag, so it may have changed the item."""
        try:
            r = transport.Remote(self.a["base"], self.a["user"], self.job["secret"], self.a.get("pin"))
            st, h, body = r.request("GET", path, None, {})
            r.close()
        except Exception:  # noqa: BLE001
            return
        if st == 200:
            try:
                had = ical.x_lines(sent.decode("utf-8", "replace"))
                has = ical.x_lines(body.decode("utf-8", "replace"))
            except ValueError:
                return
            if had and not has:
                with self.lock:
                    self.xdrop = True

    # the run
    def run(self):
        a, job = self.a, self.job
        remote = transport.Remote(a["base"], a["user"], job["secret"], a.get("pin"))
        try:
            found = dav.list_collections(remote.c, [a.get("caldav_home"), a.get("carddav_home")])
        except dav.Refused:
            return {"outcome": "sign-in"}
        except (dav.Untrusted, dav.CertificateChanged):
            return {"outcome": "certificate"}
        except dav.Unreachable as e:
            return {"outcome": "unreachable", "detail": str(e)}
        finally:
            remote.close()
        by_href = {c["remote"]: c for c in found}
        links, removed, renamed = [], [], {}
        for l in a["links"]:
            c = by_href.get(l["remote"])
            if c is None:
                removed.append(l["local"])
                continue
            if c["name"] != l.get("name"):
                renamed[l["local"]] = c["name"]
            links.append(dict(l, read_only=c["read_only"]))
        result = {"outcome": "ok", "remote_collections": found, "removed": removed, "renamed": renamed}
        if not links:
            return result

        local_fw = transport.Forwarder(self.local_sock, lambda: transport.Local(job["store"]["port"], "sync",
                                                                                 job["store"]["password"]),
                                       self.observe_local, self.failed)
        remote_fw = transport.Forwarder(self.remote_sock, lambda: transport.Remote(a["base"], a["user"], job["secret"],
                                                                                   a.get("pin")),
                                        self.observe_remote, self.failed)
        try:
            empties = self._counts(links)
            code = 0
            if empties is None:
                return dict(result, outcome="unreachable", detail=self.count_failed or "unreachable")
            if self.signin or self.certificate:
                return dict(result, outcome="sign-in" if self.signin else "certificate")
            conf = self._config(links, empties)
            out, code = self._pimsync(conf, "sync")
            if self._unexplained(out) and not (self.signin or self.certificate or self.unreachable):
                # an operation failed for no reason either side gave (a timeout): once more. pimsync
                # compares both sides again, so what went through isn't sent twice
                out, code = self._pimsync(conf, "sync")
            unexplained = self._unexplained(out)
            conflicts = 0
            m = re.findall(r"(\d+) conflicts detected", out)
            if m:
                conflicts = sum(int(x) for x in m)
            if conflicts and not (self.signin or self.certificate or self.unreachable):
                # pimsync's sync ends non-zero when it left conflicts; resolving them is the rest of the run
                rout, rcode = self._resolve(conf)
                if rcode == 0 and "No conflicts left" in rout:
                    # resolving writes the same item to both sides but leaves pimsync's status as it
                    # was: one more sync sees them equal and records it, so the next change isn't
                    # taken for another conflict
                    out2, code = self._pimsync(conf, "sync")
                    conflicts = sum(int(x) for x in re.findall(r"(\d+) conflicts detected", out2))
            result.update(conflicts=conflicts, refused=list(self.refused.values()), xdrop=self.xdrop)
        finally:
            local_fw.close()
            remote_fw.close()
        if links and code != 0 and (unexplained or not self.refused) and not (self.signin or self.certificate or self.unreachable):
            result["outcome"] = "error"
            result["detail"] = "the sync engine stopped (%d)" % code
        if self.signin:
            result["outcome"] = "sign-in"
        elif self.certificate:
            result["outcome"] = "certificate"
        elif self.unreachable:
            result["outcome"] = "unreachable"
            result["detail"] = self.unreachable
        return result

    def _unexplained(self, out):
        """How many operations of a pimsync run failed beyond the items a side refused."""
        n = sum(int(x) for x in re.findall(r"(\d+) sync operations failed", out))
        with self.lock:
            return max(0, n - len(self.refused))

    def _count(self, conn, href):
        ms = dav.propfind(conn, href, ["<d:getetag/>"], "1")
        return sum(1 for h in ms if h.rstrip("/") != href.rstrip("/"))

    def _counts(self, links):
        """{local href: on_empty} after saving what the server emptied (no item lost)."""
        out = {}
        local = transport.Local(self.job["store"]["port"], "sync", self.job["store"]["password"])
        remote = transport.Remote(self.a["base"], self.a["user"], self.job["secret"], self.a.get("pin"))
        try:
            for l in links:
                n_local = _local_count(local, l["local"])
                try:
                    n_remote = self._count(remote.c, l["remote"])
                except dav.Refused:
                    self.signin = True
                    return {}
                except (dav.Untrusted, dav.CertificateChanged):
                    self.certificate = True
                    return {}
                except dav.Unreachable as e:
                    # which collection, and why: "can't reach" alone can't be looked into
                    self.count_failed = "%s %s: %s" % (l["type"], dav.wire(l["remote"]), str(e) or "unreachable")
                    sys.stderr.write(_scrub("glassine-pim-sync: %s: couldn't count %s\n"
                                            % (self.a["base"], self.count_failed), self.job["secret"]))
                    sys.stderr.flush()
                    return None
                self.total += n_local + n_remote if not l.get("synced") else 0
                if n_local == 0 and n_remote > 0 and l.get("synced"):
                    out[l["local"]] = "sync" if l["local"] in self.job.get("empty_ok", []) else "skip"
                elif n_remote == 0 and n_local > 0 and l.get("synced"):
                    # emptied on the server: the device's items are kept as replaced versions first
                    self._save_all(local, l)
                    out[l["local"]] = "sync"
                else:
                    out[l["local"]] = "sync"
        finally:
            local.close()
            remote.close()
        return out

    def _save_all(self, local, link):
        from . import resolve
        st, h, body = local.request("REPORT", dav.wire(link["local"]), _ALL_DATA[link["type"]], {"Depth": "1",
                                                                                     "Content-Type": "application/xml"})
        if st != 207:
            return
        for href, props in dav.multistatus(body).items():
            el = props.get("{%s}calendar-data" % dav.NS["c"])
            if el is None:
                el = props.get("{%s}address-data" % dav.NS["a"])
            if el is not None and el.text:
                resolve.save_version(self.job["versions_dir"], link["local"], el.text, "device",
                                     "emptied on the server")

    def _config(self, links, empties):
        a = self.a
        port = self.job["store"]["port"]
        lines = ['status_path %s' % _q(self.job["status_dir"] + "/")]
        stor = []
        for typ in ("calendar", "addressbook"):
            dav_type = "caldav" if typ == "calendar" else "carddav"
            stor.append('storage local_%s {\n type %s\n url http://127.0.0.1:%d/me/\n socket %s\n interval 0\n}'
                        % (typ, dav_type, port, _q(self.local_sock)))
            home = a.get("caldav_home" if typ == "calendar" else "carddav_home") or a.get("principal") or "/"
            for ro in (False, True):
                stor.append('storage remote_%s%s {\n type %s\n url %s%s\n socket %s\n interval 0\n%s}'
                            % (typ, "_ro" if ro else "", dav_type, a["base"], dav.wire(home), _q(self.remote_sock),
                               " read_only\n" if ro else ""))
        lines += stor
        resolver = [sys.executable, "-m", "glassine_pim.sync.resolve", "--versions", self.job["versions_dir"],
                    "--local", self.local_sock, "--remote", self.remote_sock]
        for l in links:
            i = hashlib.sha1(l["local"].encode()).hexdigest()[:12]   # stable: pimsync keys its state by pair
            typ = l["type"]
            rem = "remote_%s%s" % (typ, "_ro" if l["read_only"] else "")
            # pimsync and the resolver get hrefs as they go on the wire
            href_a, href_b = dav.wire(l["local"]), dav.wire(l["remote"])
            cmd = " ".join(_q(x) for x in resolver + ["--collection", href_a, "--remote-collection", href_b,
                                                       "--type", typ])
            lines.append('pair c%s {\n storage_a local_%s\n storage_b %s\n collection {\n  alias c%s\n'
                         '  href_a %s\n  href_b %s\n }\n on_delete skip\n on_empty %s\n'
                         ' conflict_resolution cmd %s\n}' % (i, typ, rem, i, _q(href_a), _q(href_b),
                                                            empties.get(l["local"], "sync"), cmd))
        path = os.path.join(self.run_dir, "pimsync-%s.conf" % uuid.uuid4().hex[:8])
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            f.write("\n".join(lines) + "\n")
        self.conf_path = path
        return path

    def _pimsync(self, conf, command, answer=None, timeout=RUN_TIMEOUT):
        env = dict(os.environ)
        env.pop("http_proxy", None)
        p = subprocess.Popen([PIMSYNC, "-c", conf, "-v", "warn", command], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        with self.lock:
            self.proc = p
            if self.signin or self.certificate:
                self._stop_soon()
        buf = b""
        end = time.monotonic() + timeout
        os.set_blocking(p.stdout.fileno(), True)
        timer = threading.Timer(timeout, p.kill)
        timer.start()
        try:
            while True:
                chunk = os.read(p.stdout.fileno(), 4096)
                if not chunk:
                    break
                buf += chunk
                if answer:
                    reply = answer(buf)
                    if reply:
                        p.stdin.write(reply)
                        p.stdin.flush()
                        buf = buf + b"\x00"  # a prompt is answered once
        finally:
            timer.cancel()
            p.wait()
            with self.lock:
                self.proc = None
            try:
                p.stdin.close()
            except OSError:
                pass
        if time.monotonic() > end:
            self.unreachable = "the sync took too long"
        text = buf.decode("utf-8", "replace")
        sys.stderr.write(_scrub(text, self.job["secret"]))
        return text, p.returncode

    def _resolve(self, conf):
        def answer(buf):
            tail = buf.rsplit(b"\x00", 1)[-1]
            if tail.endswith(b"(Y)es, (N)o, or (Q)uit? "):
                return b"y\n"
            if tail.endswith(b"(E)dit, (S)kip, or (Q)uit? "):
                return b"b\n"     # a property changed on both sides: the server's (FR-047)
            if tail.endswith(b"(Q)uit? "):
                return b"q\n"     # a question this program doesn't know: stop, never wait on it
            return None
        return self._pimsync(conf, "resolve-conflicts", answer, RESOLVE_TIMEOUT)


_ALL_DATA = {
    "calendar": ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                 '<d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"/></c:filter>'
                 '</c:calendar-query>'),
    "addressbook": ('<?xml version="1.0"?><a:addressbook-query xmlns:d="DAV:" xmlns:a="urn:ietf:params:xml:ns:carddav">'
                    '<d:prop><a:address-data/></d:prop></a:addressbook-query>'),
}


def _local_count(local, href):
    st, h, body = local.request("PROPFIND", dav.wire(href), '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                                '<d:getetag/></d:prop></d:propfind>', {"Depth": "1", "Content-Type": "application/xml"})
    if st != 207:
        return 0
    return sum(1 for h in dav.multistatus(body) if h.rstrip("/") != href.rstrip("/"))


def _title(req):
    try:
        for c in ical.item_components(req.decode("utf-8", "replace")):
            return c.get("SUMMARY") or c.get("FN") or ""
    except ValueError:
        return ""
    return ""


def _line(req, name):
    """A property's text from the first lines only: the item may be too large to parse."""
    m = re.search(rb"(?mi)^%s(?:;[^:\r\n]*)?:([^\r\n]*)" % name, (req or b"")[:65536])
    return m.group(1).decode("utf-8", "replace") if m else ""


def _uid(req):
    return _line(req, b"UID")


def _title_head(req):
    return _line(req, b"SUMMARY") or _line(req, b"FN")


def _q(s):
    return '"%s"' % s.replace("\\", "\\\\").replace('"', '\\"')


def _scrub(text, secret):
    return text.replace(secret, "********") if secret else text


def main():
    job = json.load(sys.stdin)
    try:
        result = Run(job).run()
    except Exception as e:  # noqa: BLE001 -- a result, never a traceback with data in it
        result = {"outcome": "error", "detail": type(e).__name__}
    emit(result=result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
