# SPDX-License-Identifier: GPL-2.0-or-later
"""The sync engine's way out: pimsync speaks plain HTTP on a unix socket (its ``socket``
directive), and this forwards each request, adding the sign-in, to the store or, over TLS
checked by the system or pinned to the trusted certificate, to the account's server. So it
sees every answer: a refused sign-in, an item the server refused and why (FR-046), a server
that can't be reached or isn't a calendar server, a certificate that changed (FR-032)."""

import base64
import http.client
import os
import socket
import threading

from .. import dav

HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "upgrade", "host",
       "authorization", "content-length"}


def read_request(f):
    line = f.readline(65537)
    if not line:
        return None
    try:
        method, target, _ = line.decode("latin-1").split(" ", 2)
    except ValueError:
        return None
    headers = []
    while True:
        h = f.readline(65537)
        if h in (b"\r\n", b"\n", b""):
            break
        k, _, v = h.decode("latin-1").partition(":")
        headers.append((k.strip(), v.strip()))
    hl = {k.lower(): v for k, v in headers}
    if hl.get("transfer-encoding", "").lower() == "chunked":
        body = b""
        while True:
            size = int(f.readline().split(b";")[0].strip() or b"0", 16)
            if size == 0:
                while f.readline() not in (b"\r\n", b"\n", b""):
                    pass
                break
            body += f.read(size)
            f.readline()
    else:
        n = int(hl.get("content-length") or 0)
        body = f.read(n) if n else b""
    return method, target, headers, body


class Forwarder:
    """A unix socket at ``path``; ``upstream()`` makes a connection object with
    ``request(method, path, body, headers) -> (status, headers, body)``; ``observe(method,
    path, status, headers, req_body, resp_body)`` sees each exchange; ``failed(exc)`` each
    failure to reach the other side."""

    def __init__(self, path, upstream, observe=None, failed=None):
        self.path, self.upstream, self.observe, self.failed = path, upstream, observe, failed
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        os.chmod(path, 0o600)
        self.sock.listen(16)
        self.closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        up = None
        f = c.makefile("rb")
        try:
            while True:
                req = read_request(f)
                if req is None:
                    return
                method, target, headers, body = req
                if up is None:
                    up = self.upstream()
                fwd = {k: v for k, v in headers if k.lower() not in HOP}
                try:
                    st, rh, rb = up.request(method, target, body or None, fwd)
                except Exception as e:  # noqa: BLE001 -- told to pimsync as a gateway error
                    if self.failed:
                        self.failed(e)
                    msg = b"upstream unavailable"
                    c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s"
                              % (len(msg), msg))
                    return
                if self.observe:
                    self.observe(method, target, st, rh, body, rb)
                out = ["HTTP/1.1 %d %s" % (st, http.client.responses.get(st, "Status"))]
                for k, v in rh.items():
                    if k.lower() not in HOP and k.lower() != "content-encoding":
                        out.append("%s: %s" % (k, v))
                out.append("Content-Length: %d" % len(rb))
                c.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + rb)
        except (OSError, ValueError):
            return
        finally:
            f.close()
            c.close()
            if up is not None:
                up.close()

    def close(self):
        self.closed = True
        self.sock.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


class Local:
    """The store on 127.0.0.1, as the sync engine's own user."""

    def __init__(self, port, user, password):
        self.port = port
        self.auth = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()
        self.conn = None

    def request(self, method, path, body, headers):
        h = dict(headers)
        h["Authorization"] = self.auth
        h["Host"] = "127.0.0.1:%d" % self.port
        for attempt in (0, 1):
            if self.conn is None:
                self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
            try:
                self.conn.request(method, path, body=body, headers=h)
                r = self.conn.getresponse()
                return r.status, dict(r.getheaders()), r.read()
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt:
                    raise
        raise OSError("no answer from the store")

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


class Remote:
    """The account's server (dav.Connection keeps the TLS rules)."""

    def __init__(self, base, user, password, pin):
        self.c = dav.Connection(base, (user, password), pin)

    def request(self, method, path, body, headers):
        st, h, b = self.c.request(method, path, body, headers)
        return st, h, b

    def close(self):
        self.c.close()
