# SPDX-License-Identifier: GPL-2.0-or-later
"""A small WebDAV client (stdlib http.client): TLS checked by the system or pinned to one
certificate the person trusted, redirects never followed, nothing logged."""

import base64
import hashlib
import http.client
import socket
import ssl
import urllib.parse
import xml.etree.ElementTree as ET

NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "a": "urn:ietf:params:xml:ns:carddav",
      "i": "http://apple.com/ns/ical/", "cs": "http://calendarserver.org/ns/"}
TIMEOUT = 20


class Untrusted(Exception):
    """The server's certificate isn't trusted by the system (fingerprint attached)."""

    def __init__(self, host, fingerprint):
        super().__init__("untrusted certificate")
        self.host, self.fingerprint = host, fingerprint


class CertificateChanged(Exception):
    """A pinned certificate no longer matches (the new fingerprint attached)."""

    def __init__(self, host, fingerprint):
        super().__init__("certificate changed")
        self.host, self.fingerprint = host, fingerprint


class Unreachable(Exception):
    """No answer, or an answer that isn't from a calendar server (captive portal)."""


class Refused(Exception):
    """The server refused the sign-in."""


# what may stay as it is in a path on the wire (RFC 3986 pchar and "/"); everything else,
# a space, a non-ASCII letter and a literal "%" among them, is percent-encoded
_PATH_SAFE = "/:@!$&'()*+,;=~"


def wire(href):
    """A decoded href (how pim keeps them: in its records, in multistatus() and href_of())
    as it goes on the wire: percent-encoded once, as UTF-8. Hrefs of plain characters stay as
    they are."""
    return urllib.parse.quote(href, safe=_PATH_SAFE)


def unwire(path):
    """A path from the wire (from pimsync, a Location, an address typed with %20) as pim keeps
    it. Never for an href pim already keeps: a literal "%" in a name would change."""
    return urllib.parse.unquote(path)


def fingerprint(der):
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def _peer_der(host, port):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=TIMEOUT) as s:
        with ctx.wrap_socket(s, server_hostname=host) as t:
            return t.getpeercert(binary_form=True)


class Connection:
    """Keeps one connection to scheme://host:port. ``pin`` (a fingerprint) replaces the
    system's trust with that one certificate."""

    def __init__(self, base, auth=None, pin=None):
        u = urllib.parse.urlsplit(base)
        if u.scheme != "https":
            raise ValueError("not https")
        self.host, self.port = u.hostname, u.port or 443
        self.auth = auth
        self.pin = pin
        self.conn = None

    def _connect(self):
        if self.pin:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context()
        c = http.client.HTTPSConnection(self.host, self.port, timeout=TIMEOUT, context=ctx)
        try:
            c.connect()
        except ssl.SSLCertVerificationError:
            try:
                der = _peer_der(self.host, self.port)
            except OSError as e:
                raise Unreachable(str(e)) from None
            raise Untrusted(self.host, fingerprint(der)) from None
        except (OSError, ssl.SSLError) as e:
            raise Unreachable(str(e)) from None
        if self.pin:
            fp = fingerprint(c.sock.getpeercert(binary_form=True))
            if fp != self.pin:
                c.close()
                raise CertificateChanged(self.host, fp)
        self.conn = c

    def request(self, method, path, body=None, headers=None, auth=True):
        """(status, headers dict lower-cased, body bytes). ``path`` is as it goes on the wire
        (wire() of a decoded href, or a path pimsync sent), never encoded again here."""
        h = {"Host": self.host if self.port == 443 else "%s:%d" % (self.host, self.port),
             "User-Agent": "GlassineOS-pim"}
        if auth and self.auth:
            h["Authorization"] = "Basic " + base64.b64encode(("%s:%s" % self.auth).encode()).decode()
        h.update(headers or {})
        data = body.encode() if isinstance(body, str) else body
        for attempt in (0, 1):
            if self.conn is None:
                self._connect()
            try:
                self.conn.request(method, path, body=data, headers=h)
                r = self.conn.getresponse()
                out = r.read()
                return r.status, {k.lower(): v for k, v in r.getheaders()}, out
            except (http.client.HTTPException, OSError) as e:
                self.close()
                if attempt:
                    raise Unreachable(str(e)) from None
        raise Unreachable("no answer")

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


def multistatus(body):
    """{href: {prop tag: element}} of a 207 answer; raises Unreachable for anything else."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise Unreachable("not a calendar server's answer") from None
    if root.tag != "{DAV:}multistatus":
        raise Unreachable("not a calendar server's answer")
    out = {}
    for resp in root.findall("d:response", NS):
        href = unwire(resp.findtext("d:href", "", NS).strip())
        props = {}
        for ps in resp.findall("d:propstat", NS):
            if "200" not in (ps.findtext("d:status", "", NS) or ""):
                continue
            prop = ps.find("d:prop", NS)
            for p in (list(prop) if prop is not None else []):
                props[p.tag] = p
        out[href] = props
    return out


def propfind(conn, path, props, depth="0"):
    """PROPFIND of a decoded href (encoded here for the wire)."""
    body = ('<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:" xmlns:c="%s" xmlns:a="%s" '
            'xmlns:i="%s"><d:prop>%s</d:prop></d:propfind>' % (NS["c"], NS["a"], NS["i"], "".join(props)))
    st, h, b = conn.request("PROPFIND", wire(path), body, {"Depth": depth, "Content-Type": "application/xml; charset=utf-8"})
    if st == 401:
        raise Refused()
    if st != 207:
        raise Unreachable("PROPFIND %s: %d" % (path, st))
    return multistatus(b)


def href_of(el):
    if el is None:
        return None
    h = el.find("d:href", NS)
    return unwire(h.text.strip()) if h is not None and h.text else None


def collection_info(href, props):
    """A remote collection as the flow and Settings show it, or None for something else."""
    rt = props.get("{DAV:}resourcetype")
    if rt is None:
        return None
    if rt.find("c:calendar", NS) is not None:
        typ = "calendar"
        comps = props.get("{%s}supported-calendar-component-set" % NS["c"])
        names = [c.get("name") for c in comps.findall("c:comp", NS)] if comps is not None else []
        kinds = [k for n, k in (("VEVENT", "event"), ("VTODO", "todo"), ("VJOURNAL", "journal")) if not names or n in names]
    elif rt.find("a:addressbook", NS) is not None:
        typ, kinds = "addressbook", ["contact"]
    else:
        return None
    priv = props.get("{DAV:}current-user-privilege-set")
    read_only = False
    if priv is not None:
        names = {p[0].tag for p in priv.findall("d:privilege", NS) if len(p)}
        read_only = not ({"{DAV:}write", "{DAV:}all", "{DAV:}write-content", "{DAV:}bind"} & names)
    name = (props.get("{DAV:}displayname").text if props.get("{DAV:}displayname") is not None else None) \
        or href.rstrip("/").rsplit("/", 1)[-1]
    out = {"remote": href, "type": typ, "name": name, "kinds": kinds, "read_only": read_only}
    color = props.get("{%s}calendar-color" % NS["i"])
    if color is not None and color.text:
        out["color"] = color.text.strip()
    return out


COLLECTION_PROPS = ["<d:resourcetype/>", "<d:displayname/>", "<c:supported-calendar-component-set/>",
                    "<d:current-user-privilege-set/>", "<i:calendar-color/>"]


def list_collections(conn, homes):
    out = []
    for home in dict.fromkeys(h for h in homes if h):     # one home set may hold both kinds
        for href, props in propfind(conn, home, COLLECTION_PROPS, "1").items():
            if href.rstrip("/") == home.rstrip("/"):
                continue
            c = collection_info(href, props)
            if c and all(x["remote"] != c["remote"] for x in out):
                out.append(c)
    return out
