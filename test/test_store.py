# SPDX-License-Identifier: GPL-2.0-or-later
"""The store (pim spec 001 FR-001-FR-012) on the host."""

import os
import shutil
import socket
import subprocess
import time

import gi

gi.require_version("Secret", "1")
from gi.repository import Secret  # noqa: E402

from conftest import http  # noqa: E402

EVENT = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//GlassineOS//test//EN\r\n"
         "BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20261101T090000Z\r\nDTSTART:20261201T100000Z\r\n"
         "SUMMARY:{summary}\r\n{extra}END:VEVENT\r\nEND:VCALENDAR\r\n")

# app-only properties as apps write them; Radicale's own serializer changes or refuses each
X_LINES = (
    "X-GLASSINE-INK:QUJDREVGR0g=\r\n"
    "X-GLASSINE-SHOW:neaten=on;autograph=off\r\n"
    "X-GLASSINE-WITH;X-PARAM=\"a,b\":the dentist\r\n"
    "X-LIST:a\\,b,c\r\n"
    "X-BLOB;ENCODING=BASE64;VALUE=BINARY:AAECAwQFBgc=\r\n"
    "X-LONG:" + "A" * 70 + "\r\n " + "B" * 200 + "\r\n"
    "X-NOTE:café ☃\r\n"
)

CARD = ("BEGIN:VCARD\r\nVERSION:4.0\r\nUID:{uid}\r\nFN:Ada Example\r\nEMAIL:ada@example.org\r\n"
        "X-GLASSINE-INK:QUJD\r\nX-LIST:a\\,b,c\r\nitem1.X-ABLABEL:label;with;semicolons\r\n"
        "X-PHOTO;ENCODING=b;TYPE=JPEG:AAECAwQ=\r\nEND:VCARD\r\n")


def test_default_collections(person):
    cols = {c["href"]: c for c in person.call("Store", "ListCollections")}
    assert cols["/me/calendar/"]["kinds"] == ["event", "todo", "journal"]
    assert cols["/me/calendar/"]["on_this_device"] and cols["/me/calendar/"]["account"] == ""
    assert cols["/me/contacts/"]["kinds"] == ["contact"]
    assert person.call("Store", "GetDefaults") == {
        "event": "/me/calendar/", "todo": "/me/calendar/", "journal": "/me/calendar/",
        "contact": "/me/contacts/"}


def test_defaults_renamed_not_removed(person):
    st, _, _ = person.store("DELETE", "/me/calendar/")
    assert st == 403
    st, _, _ = person.store("DELETE", "/me/contacts/")
    assert st == 403
    body = ('<?xml version="1.0"?><d:propertyupdate xmlns:d="DAV:"><d:set><d:prop>'
            '<d:displayname>My diary</d:displayname></d:prop></d:set></d:propertyupdate>')
    st, _, _ = person.store("PROPPATCH", "/me/calendar/", body, {"Content-Type": "application/xml"})
    assert st == 207
    names = {c["href"]: c["name"] for c in person.call("Store", "ListCollections")}
    assert names["/me/calendar/"] == "My diary"


def test_x_properties_round_trip(person):
    """FR-005 / decision 0017: an item's app-only properties come back byte for byte, also
    after the store rebuilt its cache and was restarted."""
    ev = EVENT.format(uid="x-round-trip", summary="Dentist", extra=X_LINES)
    st, h, _ = person.put("/me/calendar/x-round-trip.ics", ev)
    assert st in (201, 204), st
    card = CARD.format(uid="card-1")
    st, _, _ = person.put("/me/contacts/card-1.vcf", card)
    assert st in (201, 204), st
    st, h1, body = person.get("/me/calendar/x-round-trip.ics")
    assert st == 200 and body.decode() == ev
    st, hc1, cbody = person.get("/me/contacts/card-1.vcf")
    assert st == 200 and cbody.decode() == card

    # the store's cache is rebuilt from the files after a restart
    person.stop()
    root = os.path.join(person.env["XDG_DATA_HOME"], "glassine-pim", "store", "collection-root", "me")
    for c in ("calendar", "contacts"):
        shutil.rmtree(os.path.join(root, c, ".Radicale.cache"), ignore_errors=True)
    person.start()
    st, h2, body = person.get("/me/calendar/x-round-trip.ics")
    assert st == 200 and body.decode() == ev
    assert h2.get("ETag") == h1.get("ETag")
    st, hc2, cbody = person.get("/me/contacts/card-1.vcf")
    assert cbody.decode() == card and hc2.get("ETag") == hc1.get("ETag")

    # and in a multiget report, as clients read many at once
    report = ('<?xml version="1.0"?><c:calendar-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
              '<d:prop><d:getetag/><c:calendar-data/></d:prop><d:href>/me/calendar/x-round-trip.ics</d:href>'
              '</c:calendar-multiget>')
    st, _, body = person.store("REPORT", "/me/calendar/", report, {"Content-Type": "application/xml", "Depth": "1"})
    assert st == 207
    assert "X-LIST:a\\,b,c" in body.decode() and "X-BLOB;ENCODING=BASE64;VALUE=BINARY:AAECAwQFBgc=" in body.decode()


def test_starts_on_first_connection_and_stops_when_idle(make_person):
    p = make_person({"GLASSINE_PIM_STORE_IDLE": "1.5"})
    url, user, pw = p.access()
    time.sleep(4)               # the first-start store has gone idle
    assert not _worker_of(p)
    t = time.monotonic()
    st, _, _ = http("PROPFIND", url, user, pw, headers={"Depth": "0"})
    assert st == 207
    assert time.monotonic() - t < 2.0          # FR-004, SC-006 (host; the device is owed)
    assert _worker_of(p)
    time.sleep(4)
    assert not _worker_of(p)
    st, _, _ = http("PROPFIND", url, user, pw, headers={"Depth": "0"})
    assert st == 207


def _worker_of(p):
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read()
            with open("/proc/%s/environ" % pid, "rb") as f:
                env = f.read()
        except OSError:
            continue
        if b"glassine_pim.store.worker" in cmd and ("XDG_DATA_HOME=" + p.env["XDG_DATA_HOME"]).encode() in env:
            return True
    return False


def test_only_this_device_and_this_person(person, make_person, other_bus):
    url, user, pw = person.access()
    port = int(url.split(":")[2].split("/")[0])
    # listening on 127.0.0.1 only (FR-002)
    out = subprocess.run(["ss", "-Hltn"], capture_output=True, text=True).stdout
    mine = [ln.split()[3] for ln in out.splitlines() if ln.split()[3].endswith(":%d" % port)]
    assert mine == ["127.0.0.1:%d" % port], mine
    # from another address of this machine: refused
    addrs = [a for a in subprocess.run(["hostname", "-i"], capture_output=True, text=True).stdout.split()
             if not a.startswith("127.") and ":" not in a]
    for a in addrs:
        s = socket.socket()
        s.settimeout(2)
        try:
            assert s.connect_ex((a, port)) != 0
        finally:
            s.close()
    # wrong password, and a second person's own credentials: refused
    assert http("PROPFIND", url, user, "not-it", headers={"Depth": "0"})[0] == 401
    other = make_person(bus_address=other_bus)
    ourl, ouser, opw = other.access()
    assert ourl != url and opw != pw
    assert http("PROPFIND", url, ouser, opw, headers={"Depth": "0"})[0] == 401
    assert http("PROPFIND", ourl, user, pw, headers={"Depth": "0"})[0] == 401
    assert http("PROPFIND", url, user, pw, headers={"Depth": "0"})[0] == 207


def test_credentials_in_secret_storage_only(person):
    url, user, pw = person.access()
    schema = Secret.Schema.new("org.glassine.Pim1.Store", Secret.SchemaFlags.NONE,
                               {"user": Secret.SchemaAttributeType.STRING})
    assert Secret.password_lookup_sync(schema, {"user": "me"}, None) == pw
    # never on disk or in a log in plain text (FR-002, FR-022)
    person.put("/me/calendar/a.ics", EVENT.format(uid="a", summary="A", extra=""))
    for top in (person.home,):
        for d, _, files in os.walk(top):
            for f in files:
                with open(os.path.join(d, f), "rb") as fh:
                    assert pw.encode() not in fh.read(), os.path.join(d, f)
    # the same credentials in the next session
    person.stop()
    person.start()
    assert person.access()[2] == pw


def test_change_seen_by_another_client(person):
    """FR-006: a client that waits is told of each change."""
    got = person.subscribe("Store", "Changed")
    person.put("/me/calendar/b.ics", EVENT.format(uid="b", summary="B", extra=""))
    assert person.pump(5, until=lambda: ("/me/calendar/", "/me/calendar/b.ics", "put") in got), got
    person.store("DELETE", "/me/calendar/b.ics")
    assert person.pump(5, until=lambda: ("/me/calendar/", "/me/calendar/b.ics", "delete") in got), got
