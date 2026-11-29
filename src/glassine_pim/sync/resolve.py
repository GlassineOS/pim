# SPDX-License-Identifier: GPL-2.0-or-later
"""pimsync's conflict command (FR-044): for an item changed on the device and on the server,
the version changed later wins as a whole item, never a mix; the other is kept, unchanged, as
a replaced version for 30 days.

"Later" is the time each side recorded when it took the change (the store's and the server's
getlastmodified); without those, the item's own LAST-MODIFIED/DTSTAMP/REV; when those don't
decide either, the device's version wins. Called as
  resolve.py --versions DIR --collection LOCAL --remote-collection REMOTE --type T
             --local SOCK --remote SOCK  FILE_A FILE_B
with A the store's version and B the server's, the collections as they go on the wire
(dav.wire()); it writes the winner into both files in place
(pimsync reads them back through its own file handles)."""

import argparse
import email.utils
import http.client
import json
import os
import socket
import sys
import time
import uuid
import xml.etree.ElementTree as ET

from .. import dav, ical

KEEP_DAYS = 30


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(self.path)


def _request(sock, method, path, body, depth):
    try:
        c = UnixHTTP(sock)
        c.request(method, path, body.encode(), {"Depth": depth, "Content-Type": "application/xml"})
        r = c.getresponse()
        data = r.read()
        c.close()
    except OSError:
        return None
    if r.status != 207:
        return None
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def recorded_time(sock, collection, uid, typ):
    """The getlastmodified the side recorded for the item with this UID, as a timestamp: the
    item found by its UID (a REPORT), its time read with PROPFIND (servers such as Radicale
    give getlastmodified there only)."""
    if typ == "calendar":
        body = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                '<d:prop><d:getlastmodified/></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter '
                'name="%s"><c:prop-filter name="UID"><c:text-match collation="i;octet">%s</c:text-match>'
                '</c:prop-filter></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')
        kinds = ("VEVENT", "VTODO", "VJOURNAL")
    else:
        body = ('<?xml version="1.0"?><a:addressbook-query xmlns:d="DAV:" xmlns:a="urn:ietf:params:xml:ns:carddav">'
                '<d:prop><d:getlastmodified/></d:prop><a:filter><a:prop-filter name="UID"><a:text-match '
                'collation="i;octet" match-type="equals">%s</a:text-match></a:prop-filter></a:filter>'
                '</a:addressbook-query>')
        kinds = (None,)
    body = body.replace("<d:getlastmodified/>", "<d:getetag/>")
    for kind in kinds:
        q = body % ((kind, _x(uid)) if kind else (_x(uid),))
        root = _request(sock, "REPORT", collection, q, "1")
        if root is None:
            continue
        for href in root.iter("{DAV:}href"):
            if not href.text:
                continue
            props = _request(sock, "PROPFIND", href.text.strip(), '<?xml version="1.0"?><d:propfind '
                             'xmlns:d="DAV:"><d:prop><d:getlastmodified/></d:prop></d:propfind>', "0")
            if props is None:
                continue
            for el in props.iter("{DAV:}getlastmodified"):
                if el.text:
                    try:
                        return email.utils.parsedate_to_datetime(el.text.strip()).timestamp()
                    except (TypeError, ValueError):
                        pass
    return None


def _x(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def save_version(versions_dir, collection, text, side, reason="changed in two places"):
    """Keep one replaced version; returns its id."""
    os.makedirs(versions_dir, mode=0o700, exist_ok=True)
    try:
        info = ical.info(text)
    except ValueError:
        info = {"uid": None}
    title = ""
    try:
        for c in ical.item_components(text):
            title = c.get("SUMMARY") or c.get("FN") or ""
            break
    except ValueError:
        pass
    vid = "%d-%s" % (time.time(), uuid.uuid4().hex[:8])
    rec = {"id": vid, "uid": info.get("uid") or "", "collection": collection, "side": side, "saved": int(time.time()),
           "title": title, "reason": reason, "text": text}
    path = os.path.join(versions_dir, vid + ".json")
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rec, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(path + ".tmp", path)
    return vid


def expire(versions_dir, now=None):
    now = now or time.time()
    try:
        names = os.listdir(versions_dir)
    except FileNotFoundError:
        return
    for n in names:
        p = os.path.join(versions_dir, n)
        try:
            with open(p, encoding="utf-8") as f:
                if json.load(f)["saved"] < now - KEEP_DAYS * 86400:
                    os.unlink(p)
        except (OSError, ValueError, KeyError):
            continue


def choose(a, b, ta, tb):
    """'a' or 'b': the later of the two."""
    if ta is not None and tb is not None and ta != tb:
        return "a" if ta > tb else "b"
    try:
        ma, mb = ical.info(a)["modified"], ical.info(b)["modified"]
    except ValueError:
        return "a"
    if ma and mb and ma != mb:
        return "a" if ma > mb else "b"
    return "a"


def write_in_place(path, text):
    with open(path, "r+", encoding="utf-8", newline="") as f:
        f.seek(0)
        f.write(text)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())


def main(argv=None):
    ap = argparse.ArgumentParser()
    for opt in ("--versions", "--collection", "--remote-collection", "--type", "--local", "--remote"):
        ap.add_argument(opt, required=True)
    ap.add_argument("a")
    ap.add_argument("b")
    o = ap.parse_args(argv)
    with open(o.a, encoding="utf-8", newline="") as f:
        a = f.read()
    with open(o.b, encoding="utf-8", newline="") as f:
        b = f.read()
    try:
        uid = ical.info(a)["uid"] or ical.info(b)["uid"]
    except ValueError:
        uid = None
    ta = recorded_time(o.local, o.collection, uid, o.type) if uid else None
    tb = recorded_time(o.remote, o.remote_collection, uid, o.type) if uid else None
    win = choose(a, b, ta, tb)
    winner, loser, side = (a, b, "server") if win == "a" else (b, a, "device")
    save_version(o.versions, dav.unwire(o.collection), loser, side)
    write_in_place(o.a, winner)
    write_in_place(o.b, winner)
    return 0


if __name__ == "__main__":
    sys.exit(main())
