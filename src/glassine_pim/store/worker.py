# SPDX-License-Identifier: GPL-2.0-or-later
"""glassine-pim-store: the person's store, started by the account service on the first
connection with the listening socket already bound (127.0.0.1 only), ending itself when no
client has used it for a while (FR-004).

It is the only program that writes the items (FR-005). It tells the account service of each
change on a pipe (one JSON line per change; FR-006), refuses removing the on-this-device
collections (FR-010), and keeps the device's app-only properties when the sync engine brings a
version that lost all of them (FR-045)."""

import base64
import io
import json
import os
import socket
import socketserver
import sys
import threading
import time
import wsgiref.simple_server

import radicale
import radicale.server
import radicale.log

from .. import ical, paths
from . import radicale_glue

# the largest item the store keeps, in bytes (Radicale's own limit)
MAX_ITEM = int(paths.seconds("MAX_ITEM", 10000000))
WRITES = {"PUT", "DELETE", "MOVE", "PROPPATCH", "MKCOL", "MKCALENDAR"}

DEFAULTS = {
    "/me/calendar/": {"tag": "VCALENDAR", "D:displayname": "On this device",
                      "C:supported-calendar-component-set": "VEVENT,VTODO,VJOURNAL"},
    "/me/contacts/": {"tag": "VADDRESSBOOK", "D:displayname": "On this device"},
}


class Feed:
    def __init__(self, fd):
        self.f = os.fdopen(fd, "w", buffering=1, encoding="utf-8") if fd is not None else None
        self.lock = threading.Lock()

    def send(self, **event):
        if self.f is None:
            return
        with self.lock:
            try:
                self.f.write(json.dumps(event) + "\n")
            except (BrokenPipeError, ValueError):
                self.f = None


def basic_user(environ):
    h = environ.get("HTTP_AUTHORIZATION", "")
    if not h.startswith("Basic "):
        return ""
    try:
        return base64.b64decode(h[6:]).decode().partition(":")[0]
    except ValueError:
        return ""


def coll_of(path):
    parts = [p for p in path.split("/") if p]
    return "/" + "/".join(parts[:2]) + "/" if len(parts) >= 2 else None


class Middleware:
    def __init__(self, app, feed, protected):
        self.app, self.feed, self.protected = app, feed, set(protected)
        self.lock = threading.Lock()
        self.active = 0
        self.last = time.monotonic()

    def _internal_get(self, environ, path):
        env = {k: v for k, v in environ.items() if not k.startswith("wsgi.input")}
        env.update({"REQUEST_METHOD": "GET", "PATH_INFO": path, "CONTENT_LENGTH": "0",
                    "wsgi.input": io.BytesIO(b"")})
        for k in ("HTTP_IF_MATCH", "HTTP_IF_NONE_MATCH", "CONTENT_TYPE", "HTTP_DEPTH"):
            env.pop(k, None)
        status = []
        body = b"".join(self.app(env, lambda s, h, e=None: status.append(s)))
        return body.decode("utf-8", "replace") if status and status[0].startswith("200") else None

    def __call__(self, environ, start_response):
        with self.lock:
            self.active += 1
        try:
            return self._call(environ, start_response)
        finally:
            with self.lock:
                self.active -= 1
                self.last = time.monotonic()

    def _call(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "")
        path = environ.get("PATH_INFO", "")
        user = basic_user(environ)
        radicale_glue.REQUEST.login = user
        norm = "/" + "/".join(p for p in path.split("/") if p) + "/"
        if method in ("DELETE", "MOVE") and norm in self.protected:
            start_response("403 Forbidden", [("Content-Type", "text/plain")])
            return [b"The on-this-device collections can't be removed.\n"]
        note = kind = None
        if method == "PUT":
            n = int(environ.get("CONTENT_LENGTH") or 0)
            if n > MAX_ITEM:
                # refused unread: checking a very large item takes longer than a client waits, and
                # every other request waits with it
                while n > 0:
                    got = environ["wsgi.input"].read(min(n, 1 << 16))
                    if not got:
                        break
                    n -= len(got)
                start_response("413 Content Too Large", [("Content-Type", "text/plain")])
                return [b"The item is too large.\n"]
            body = environ["wsgi.input"].read(n) if n else b""
            text = body.decode("utf-8", "replace")
            try:
                kind = ical.KIND_NAMES.get(ical.info(text)["kind"])
            except ValueError:
                pass
            current = self._internal_get(environ, path) if user == "sync" else None
            if current:
                try:
                    kept = ical.keep_x_props(current, text)
                except ValueError:
                    kept = None
                if kept is not None:
                    body, note = kept.encode("utf-8"), "kept-x"
            environ["wsgi.input"] = io.BytesIO(body)
            environ["CONTENT_LENGTH"] = str(len(body))
        result = []

        def sr(status, headers, exc_info=None):
            result.append(status)
            return start_response(status, headers, exc_info)

        out = self.app(environ, sr)
        if method in WRITES and result and result[0][:1] == "2":
            ev = {"user": user, "method": method, "path": path, "status": int(result[0][:3]),
                  "agent": environ.get("HTTP_USER_AGENT", "")}
            if method == "MOVE":
                ev["to"] = environ.get("HTTP_DESTINATION", "")
            if note:
                ev["note"] = note
            if kind:
                ev["kind"] = kind
            self.feed.send(**ev)
        return out


class Server(socketserver.ThreadingMixIn, wsgiref.simple_server.WSGIServer):
    daemon_threads = True

    def __init__(self, sock, app):
        super().__init__(sock.getsockname()[:2], radicale.server.RequestHandler, bind_and_activate=False)
        self.socket.close()
        self.socket = sock
        self.server_name, self.server_port = "127.0.0.1", sock.getsockname()[1]
        self.setup_environ()
        self.set_app(app)


def ensure_defaults(app):
    storage = app._storage
    with storage.acquire_lock("w"):
        if not list(storage.discover("/me/", depth="0")):
            storage.create_collection("/me/")
        for href, props in DEFAULTS.items():
            if not list(storage.discover(href, depth="0")):
                storage.create_collection(href, props=dict(props))


def main(argv=None):
    listen_fd = int(os.environ["GLASSINE_PIM_LISTEN_FD"])
    feed_fd = os.environ.get("GLASSINE_PIM_FEED_FD")
    users = os.environ["GLASSINE_PIM_USERS"]
    meta = os.path.join(paths.state_dir(), "collections.json")
    idle = paths.seconds("STORE_IDLE", 300)
    radicale_glue.verbatim()
    radicale.log.setup()
    conf = radicale_glue.configuration(paths.store_root(), users, meta)
    radicale.log.set_level(conf.get("logging", "level"), conf.get("logging", "backtrace_on_debug"))
    app = radicale.Application(conf)
    ensure_defaults(app)
    feed = Feed(int(feed_fd) if feed_fd else None)
    mw = Middleware(app, feed, DEFAULTS)
    sock = socket.socket(fileno=listen_fd)
    srv = Server(sock, mw)

    def watch():
        while True:
            time.sleep(min(5.0, max(0.2, idle / 4)))
            with mw.lock:
                if mw.active == 0 and time.monotonic() - mw.last > idle:
                    break
        srv.shutdown()

    threading.Thread(target=watch, daemon=True).start()
    feed.send(event="ready")
    srv.serve_forever(poll_interval=0.5)
    # the listening socket stays the account service's
    srv.socket.detach()
    return 0


if __name__ == "__main__":
    sys.exit(main())
