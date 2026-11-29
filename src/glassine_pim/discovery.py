# SPDX-License-Identifier: GPL-2.0-or-later
"""Finding a calendar and contacts service from what the person typed (FR-031, FR-032): the
address itself, then the standard discovery of its domain (RFC 6764: /.well-known/ and DNS
SRV/TXT). Connects only to the typed host and to hosts the caller accepted (FR-067)."""

import json
import urllib.parse

from . import dav


class Insecure(Exception):
    """An address without encryption (http)."""


class NotFound(Exception):
    pass


class OtherHost(Exception):
    """Discovery points to a host the person hasn't accepted."""

    def __init__(self, host, url):
        super().__init__(host)
        self.host, self.url = host, url


def parse_address(text, kind):
    """(base URL "https://host[:port]", path, domain) from a full address, a host, a domain, or
    (other servers) name@example.org."""
    t = text.strip()
    if not t:
        raise NotFound("empty")
    if kind == "other" and "@" in t and "://" not in t and "/" not in t:
        t = t.rsplit("@", 1)[1]
    if "://" not in t:
        t = "https://" + t
    u = urllib.parse.urlsplit(t)
    if u.scheme == "http":
        raise Insecure()
    if u.scheme != "https" or not u.hostname:
        raise NotFound(text)
    base = "https://" + u.hostname + (":%d" % u.port if u.port and u.port != 443 else "")
    return base, dav.unwire(u.path) or "/", u.hostname


def host_of(url):
    return urllib.parse.urlsplit(url).hostname


class Finder:
    """One discovery run. ``conn_for(base)`` makes a dav.Connection with the right trust;
    ``accepted`` is the set of hosts the person said yes to."""

    def __init__(self, conn_for, accepted):
        self.conn_for = conn_for
        self.accepted = accepted

    def _allowed(self, url):
        h = host_of(url)
        if h not in self.accepted:
            raise OtherHost(h, url)

    def find(self, base, path, domain):
        """{"base", "principal", "caldav_home", "carddav_home"}; raises NotFound, dav.Refused,
        dav.Untrusted, dav.CertificateChanged, OtherHost."""
        tried = []
        # 1. the address itself
        found = self._context(base, path, tried)
        # 2. /.well-known/ on the typed host, 3. SRV/TXT of the domain
        if not found:
            for svc in ("caldav", "carddav"):
                found = self._well_known(base, svc, tried) or self._srv(domain, svc, tried)
                if found:
                    break
        if not found:
            raise NotFound(domain)
        return found

    def _context(self, base, path, tried):
        self._allowed(base)
        conn = self.conn_for(base)
        try:
            ms = dav.propfind(conn, path, ["<d:current-user-principal/>", "<c:calendar-home-set/>",
                                           "<a:addressbook-home-set/>"])
        except dav.Unreachable:
            return None
        principal = None
        for props in ms.values():
            principal = dav.href_of(props.get("{DAV:}current-user-principal")) or principal
        if not principal:
            return None
        ms = dav.propfind(conn, principal, ["<c:calendar-home-set/>", "<a:addressbook-home-set/>"])
        cal = card = None
        for props in ms.values():
            cal = dav.href_of(props.get("{%s}calendar-home-set" % dav.NS["c"])) or cal
            card = dav.href_of(props.get("{%s}addressbook-home-set" % dav.NS["a"])) or card
        if not (cal or card):
            return None
        return {"base": base, "principal": principal, "caldav_home": cal, "carddav_home": card}

    def _follow(self, url, tried):
        u = urllib.parse.urlsplit(url)
        base = "https://" + u.hostname + (":%d" % u.port if u.port and u.port != 443 else "")
        return self._context(base, dav.unwire(u.path) or "/", tried)

    def _well_known(self, base, svc, tried):
        self._allowed(base)
        conn = self.conn_for(base)
        try:
            st, h, _ = conn.request("PROPFIND", "/.well-known/" + svc, '<?xml version="1.0"?><d:propfind '
                                    'xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>',
                                    {"Depth": "0", "Content-Type": "application/xml"})
        except dav.Unreachable:
            return None
        if st in (301, 302, 303, 307, 308) and h.get("location"):
            target = urllib.parse.urljoin(base + "/", h["location"])
            if urllib.parse.urlsplit(target).scheme != "https":
                return None
            return self._follow(target, tried)
        if st == 207:
            return self._context(base, "/.well-known/" + svc, tried)
        if st == 401:
            raise dav.Refused()
        return None

    def _srv(self, domain, svc, tried):
        try:
            import dns.resolver
        except ImportError:
            return None
        name = "_%ss._tcp.%s" % (svc, domain)
        try:
            answers = sorted(dns.resolver.resolve(name, "SRV", lifetime=10), key=lambda r: (r.priority, -r.weight))
        except Exception:  # noqa: BLE001 -- no record, no DNS: nothing found here
            return None
        path = None
        try:
            for t in dns.resolver.resolve(name, "TXT", lifetime=10):
                for s in t.strings:
                    s = s.decode()
                    if s.startswith("path="):
                        path = dav.unwire(s[5:])     # a URL path (RFC 6764), as it goes on the wire
        except Exception:  # noqa: BLE001
            pass
        for r in answers:
            target = str(r.target).rstrip(".")
            if target in ("", "."):
                continue
            base = "https://" + target + (":%d" % r.port if r.port != 443 else "")
            self._allowed(base)
            found = self._context(base, path, tried) if path else None
            found = found or self._well_known(base, svc, tried)
            if found:
                return found
        return None


def has_srv(domain):
    try:
        import dns.resolver
    except ImportError:
        return False
    for svc in ("caldavs", "carddavs"):
        try:
            dns.resolver.resolve("_%s._tcp.%s" % (svc, domain), "SRV", lifetime=10)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def nextcloud_login(conn):
    """Start Nextcloud's Login Flow v2: (login URL, poll endpoint, token) or None."""
    st, h, body = conn.request("POST", "/index.php/login/v2", b"", {"Content-Length": "0"}, auth=False)
    if st != 200:
        return None
    try:
        j = json.loads(body)
        return j["login"], j["poll"]["endpoint"], j["poll"]["token"]
    except (ValueError, KeyError, TypeError):
        return None


def nextcloud_poll(conn, endpoint, token):
    """(server, loginName, appPassword) once granted, else None."""
    path = urllib.parse.urlsplit(endpoint).path
    st, h, body = conn.request("POST", path, "token=" + urllib.parse.quote(token),
                               {"Content-Type": "application/x-www-form-urlencoded"}, auth=False)
    if st != 200:
        return None
    try:
        j = json.loads(body)
        return j["server"], j["loginName"], j["appPassword"]
    except (ValueError, KeyError, TypeError):
        return None


def nextcloud_revoke(conn):
    """Give back an app password the flow got but won't use (Cancel after the sign-in)."""
    try:
        conn.request("DELETE", "/ocs/v2.php/core/apppassword", None, {"OCS-APIREQUEST": "true"})
    except (dav.Unreachable, dav.CertificateChanged, dav.Untrusted):
        pass
