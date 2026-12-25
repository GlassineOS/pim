# SPDX-License-Identifier: GPL-2.0-or-later
"""Test calendar servers on 127.0.0.1: a plain Radicale behind a TLS front run in the test
process. The front can act as a Nextcloud (its Login Flow v2), strip X- properties and ETags
like a server that keeps only standard data, or answer like a captive portal."""

import base64
import http.client
import http.server
import json
import os
import secrets
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import uuid


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Certs:
    """A test CA (the system's trust in the tests), a certificate it signed for localhost and
    127.0.0.1, and two self-signed ones nobody trusts."""

    def __init__(self, d):
        self.d = d
        os.makedirs(d, exist_ok=True)
        run = lambda *a: subprocess.run(a, check=True, capture_output=True, cwd=d)  # noqa: E731
        run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
            "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=pim test CA",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
        with open(os.path.join(d, "san.ext"), "w") as f:
            f.write("subjectAltName=DNS:localhost,IP:127.0.0.1\n")
        run("openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
            "-keyout", "good.key", "-out", "good.csr", "-subj", "/CN=localhost")
        run("openssl", "x509", "-req", "-in", "good.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", "good.pem", "-days", "2", "-extfile", "san.ext")
        for n in ("self1", "self2"):
            run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                "-keyout", n + ".key", "-out", n + ".pem", "-days", "2", "-subj", "/CN=localhost",
                "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1")
        self.ca = os.path.join(d, "ca.pem")

    def pair(self, name):
        return os.path.join(self.d, name + ".pem"), os.path.join(self.d, name + ".key")

    def fingerprint(self, name):
        der = ssl.PEM_cert_to_DER_cert(open(self.pair(name)[0]).read())
        import hashlib
        h = hashlib.sha256(der).hexdigest().upper()
        return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


class Radicale:
    """A plain Radicale, users in a plain htpasswd file."""

    def __init__(self, d, users, max_size=None):
        self.d = d
        os.makedirs(d, exist_ok=True)
        self.port = free_port()
        self.users_path = os.path.join(d, "users")
        self.users = dict(users)
        self._write_users()
        self.rights_path = os.path.join(d, "rights")
        self.read_only([])
        conf = os.path.join(d, "config")
        with open(conf, "w") as f:
            f.write("[server]\nhosts = 127.0.0.1:%d\n%s[auth]\ntype = htpasswd\nhtpasswd_filename = %s\n"
                    "htpasswd_encryption = plain\ncache_logins = False\n[rights]\ntype = from_file\nfile = %s\n"
                    "[storage]\nfilesystem_folder = %s\n[logging]\nlevel = warning\n"
                    % (self.port, "max_content_length = %d\n" % max_size if max_size else "", self.users_path,
                       self.rights_path, os.path.join(d, "collections")))
        self.conf = conf
        self._start()

    def _start(self):
        self.log = open(os.path.join(self.d, "log"), "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "radicale", "--config", self.conf], stdout=self.log,
                                     stderr=self.log)
        end = time.monotonic() + 15
        while time.monotonic() < end:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("radicale didn't start")

    def read_only(self, names):
        """Make the user's collections with these names read-only (Radicale reads the file
        when it starts: restart() after)."""
        rules = ["[root]\nuser: .+\ncollection:\npermissions: R\n",
                 "[principal]\nuser: .+\ncollection: {user}\npermissions: RW\n"]
        for i, n in enumerate(names):
            rules.append("[ro%d]\nuser: .+\ncollection: {user}/%s\npermissions: r\n" % (i, n))
        rules.append("[collections]\nuser: .+\ncollection: {user}/[^/]+\npermissions: rw\n")
        with open(self.rights_path, "w") as f:
            f.write("\n".join(rules))

    def _write_users(self):
        with open(self.users_path, "w") as f:
            f.write("".join("%s:%s\n" % kv for kv in self.users.items()))

    def set_password(self, user, pw):
        self.users[user] = pw
        self._write_users()

    def request(self, method, path, body=None, headers=None, user=None, script=""):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = dict(headers or {})
        if user:
            h["Authorization"] = "Basic " + base64.b64encode(("%s:%s" % (user, self.users[user])).encode()).decode()
        if script:
            h["X-Script-Name"] = script
        c.request(method, path, body=body.encode() if isinstance(body, str) else body, headers=h)
        r = c.getresponse()
        out = r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        c.close()
        return out

    def mkcalendar(self, user, name, display, comps=("VEVENT", "VTODO")):
        body = ('<?xml version="1.0"?><c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set>'
                '<d:prop><d:displayname>%s</d:displayname><c:supported-calendar-component-set>%s'
                '</c:supported-calendar-component-set></d:prop></d:set></c:mkcalendar>'
                % (display, "".join('<c:comp name="%s"/>' % c for c in comps)))
        st = self.request("MKCALENDAR", "/%s/%s/" % (user, name), body, user=user)[0]
        assert st == 201, st
        return "/%s/%s/" % (user, name)

    def mkaddressbook(self, user, name, display):
        body = ('<?xml version="1.0"?><d:mkcol xmlns:d="DAV:" xmlns:a="urn:ietf:params:xml:ns:carddav"><d:set>'
                '<d:prop><d:resourcetype><d:collection/><a:addressbook/></d:resourcetype><d:displayname>%s'
                '</d:displayname></d:prop></d:set></d:mkcol>' % display)
        st = self.request("MKCOL", "/%s/%s/" % (user, name), body, user=user)[0]
        assert st == 201, st
        return "/%s/%s/" % (user, name)

    def put(self, user, href, text):
        return self.request("PUT", href, text, {"Content-Type": "text/calendar" if "VCALENDAR" in text
                                                else "text/vcard"}, user=user)

    def get(self, user, href):
        return self.request("GET", href, user=user)

    def items(self, user, coll):
        st, _, body = self.request("PROPFIND", coll, '<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
                                   '<d:getetag/></d:prop></d:propfind>', {"Depth": "1"}, user=user)
        import re
        hrefs = [h for h in re.findall(r"<(?:\w+:)?href>([^<]+)</", body.decode()) if h.rstrip("/") != coll.rstrip("/")]
        out = {}
        for h in hrefs:
            out[h] = self.get(user, h)[2].decode()
        return out

    def stop(self):
        self.proc.terminate()
        self.proc.wait()
        self.log.close()

    def restart(self):
        self.stop()
        self._start()


class Front:
    """HTTPS on 127.0.0.1 in front of a Radicale. ``mode``: "dav" (plain), "nextcloud" (Login
    Flow v2 + DAV under /remote.php/dav, signed in with app passwords), "strip" (X- lines and
    PUT ETags dropped), "portal" (every answer is a web page). ``redirect`` sends
    /.well-known/ to another address."""

    def __init__(self, backend, certs, cert="good", mode="dav", redirect=None, port=None):
        self.backend, self.mode, self.redirect = backend, mode, redirect
        self.certs = certs
        self.port = port or free_port()
        self.logins = {}       # token -> granted user or None
        self.app_passwords = {}  # app password -> user
        self.revoked = []
        self.requests = []
        self.hold = None         # an Event: while set here, every request waits on it
        self.held = 0            # how many requests have reached the hold
        self.fail = set()        # paths whose PROPFIND fails (500, not a DAV answer)
        self.cert = cert
        self._serve()

    def _serve(self):
        front = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except (ssl.SSLError, ConnectionError):
                    self.close_connection = True

            def _any(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                front.requests.append((self.command, self.path))
                st, h, out = front.handle(self.command, self.path, dict(self.headers), body)
                self.send_response(st)
                for k, v in h.items():
                    if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_PUT = do_POST = do_DELETE = do_PROPFIND = do_PROPPATCH = do_REPORT = do_OPTIONS = _any
            do_MKCOL = do_MKCALENDAR = do_MOVE = do_HEAD = _any

        class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.httpd = S(("127.0.0.1", self.port), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*self.certs.pair(self.cert))
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base(self):
        return "https://localhost:%d" % self.port

    def restart(self, cert):
        self.stop()
        self.cert = cert
        self._serve()

    def grant(self, user):
        for t, u in self.logins.items():
            if u is None:
                self.logins[t] = user
                return t
        raise AssertionError("no login waiting")

    def handle(self, method, path, headers, body):
        ev = self.hold
        if ev is not None:
            self.held += 1
            ev.wait(60)
        if self.mode == "portal":
            return 200, {"Content-Type": "text/html"}, b"<html><body>Sign in to the network</body></html>"
        if method == "PROPFIND" and path in self.fail:
            return 500, {"Content-Type": "text/plain"}, b"broken"
        if self.redirect and path.startswith("/.well-known/"):
            return 301, {"Location": self.redirect}, b""
        if self.mode == "nextcloud":
            if path == "/index.php/login/v2" and method == "POST":
                t = secrets.token_hex(16)
                self.logins[t] = None
                return 200, {"Content-Type": "application/json"}, json.dumps({
                    "poll": {"token": t, "endpoint": self.base + "/index.php/login/v2/poll"},
                    "login": self.base + "/login/v2/flow/" + t}).encode()
            if path == "/index.php/login/v2/poll" and method == "POST":
                t = body.decode().split("token=", 1)[-1]
                u = self.logins.get(t)
                if not u:
                    return 404, {}, b"[]"
                del self.logins[t]
                pw = "app-" + uuid.uuid4().hex
                self.app_passwords[pw] = u
                return 200, {"Content-Type": "application/json"}, json.dumps({
                    "server": self.base, "loginName": u, "appPassword": pw}).encode()
            if path == "/ocs/v2.php/core/apppassword" and method == "DELETE":
                u, pw = _basic(headers)
                if self.app_passwords.pop(pw, None):
                    self.revoked.append(pw)
                return 200, {}, b""
            if path.startswith("/.well-known/"):
                return 301, {"Location": "/remote.php/dav/"}, b""
            if not path.startswith("/remote.php/dav"):
                return 404, {}, b""
            u, pw = _basic(headers)
            if self.app_passwords.get(pw) != u:
                return 401, {"WWW-Authenticate": 'Basic realm="Nextcloud"'}, b""
            h = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "host", "content-length")}
            st, rh, out = self.backend.request(method, path[len("/remote.php/dav"):] or "/", body or None, h, user=u,
                                               script="/remote.php/dav")
            return st, rh, out
        h = {k: v for k, v in headers.items() if k.lower() not in ("host", "content-length")}
        if self.mode == "strip" and method == "PUT":
            body = b"".join(ln for ln in body.splitlines(True) if not ln.startswith(b"X-"))
        c = http.client.HTTPConnection("127.0.0.1", self.backend.port, timeout=30)
        c.request(method, path, body=body or None, headers=h)
        r = c.getresponse()
        rh = {k: v for k, v in r.getheaders()}
        out = r.read()
        c.close()
        if self.mode == "strip" and method == "PUT":
            rh = {k: v for k, v in rh.items() if k.lower() != "etag"}
        return r.status, rh, out

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _basic(headers):
    a = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    if not a.startswith("Basic "):
        return None, None
    u, _, pw = base64.b64decode(a[6:]).decode().partition(":")
    return u, pw
