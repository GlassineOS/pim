# SPDX-License-Identifier: GPL-2.0-or-later
"""The desktop's calendar layer (EDS) as a client of the store (FR-013, decision 0017), and the
two of decision 0017's device checks that a host can try first: an EDS edit keeps another
app's X- properties, and EDS sees another client's change without waiting for its poll."""

import configparser
import os
import subprocess
import time

import pytest

import gi

from conftest import NAME  # noqa: F401

gi.require_version("EDataServer", "1.2")
gi.require_version("ECal", "2.0")
gi.require_version("ICalGLib", "3.0")
from gi.repository import ECal, EDataServer, Gio, GLib, ICalGLib  # noqa: E402

from test_store import EVENT  # noqa: E402

pytestmark = pytest.mark.skipif(not os.path.exists("/usr/libexec/evolution-source-registry"),
                                reason="Evolution Data Server is not installed")

PLANNER_X = ("X-GLASSINE-KIND:event\r\nX-GLASSINE-INK:QUJDREVGR0g=\r\n"
             "X-GLASSINE-WITH:the dentist\r\n")
# An X- value is TEXT unless it says otherwise (RFC 5545 3.8.8.2), so a bare ";" in it is
# not valid and EDS (libical) writes it escaped; the value read back is the same.
PLANNER_X_UNESCAPED = "X-GLASSINE-SHOW:neaten=on;autograph=off\r\n"


def text_value(line):
    v = line.split(":", 1)[1]
    out, i = "", 0
    while i < len(v):
        if v[i] == "\\" and i + 1 < len(v):
            out += {"n": "\n", "N": "\n"}.get(v[i + 1], v[i + 1])
            i += 2
        else:
            out += v[i]
            i += 1
    return out


def sources(p):
    d = os.path.join(p.env["XDG_CONFIG_HOME"], "evolution", "sources")
    out = {}
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        cp = configparser.RawConfigParser()
        cp.optionxform = str
        cp.read(os.path.join(d, f))
        out[f[:-len(".source")]] = cp
    return out


@pytest.fixture
def eds_person(make_person):
    p = make_person({"GLASSINE_PIM_EDS": "1", "GSETTINGS_BACKEND": "keyfile"})
    yield p
    subprocess.run(["pkill", "-f", "evolution-"], check=False)
    time.sleep(0.5)


def test_sources_follow_collections(eds_person):
    p = eds_person
    s = sources(p)
    cal, con = s["glassine-pim-calendar"], s["glassine-pim-contacts"]
    url = p.access()[0]
    port = url.split(":")[2].split("/")[0]
    assert cal["Data Source"]["DisplayName"] == "On this device"
    assert {"Calendar", "Task List", "Memo List"} <= set(cal.sections())
    assert cal["Calendar"]["BackendName"] == "caldav"
    assert cal["Authentication"]["Host"] == "127.0.0.1" and cal["Authentication"]["Port"] == port
    assert cal["WebDAV Backend"]["ResourcePath"] == "/me/calendar/"
    assert con["Address Book"]["BackendName"] == "carddav"
    # every source is the store: no other host, ever (decision 0017)
    for cp in s.values():
        assert cp["Authentication"]["Host"] == "127.0.0.1"
    # a collection made by a client gets a source; renamed and removed with it
    mk = ('<?xml version="1.0"?><c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
          '<d:set><d:prop><d:displayname>Work</d:displayname></d:prop></d:set></c:mkcalendar>')
    assert p.store("MKCALENDAR", "/me/work/", mk, {"Content-Type": "application/xml"})[0] == 201
    assert p.pump(5, until=lambda: "glassine-pim-work" in sources(p))
    assert sources(p)["glassine-pim-work"]["Data Source"]["DisplayName"] == "Work"
    pp = ('<?xml version="1.0"?><d:propertyupdate xmlns:d="DAV:"><d:set><d:prop>'
          '<d:displayname>Office</d:displayname></d:prop></d:set></d:propertyupdate>')
    assert p.store("PROPPATCH", "/me/work/", pp, {"Content-Type": "application/xml"})[0] == 207
    assert p.pump(5, until=lambda: sources(p)["glassine-pim-work"]["Data Source"]["DisplayName"] == "Office")
    assert p.store("DELETE", "/me/work/")[0] in (200, 204)
    assert p.pump(5, until=lambda: "glassine-pim-work" not in sources(p))


def test_defaults_are_eds_defaults(eds_person):
    kf = os.path.join(eds_person.env["XDG_CONFIG_HOME"], "glib-2.0", "settings", "keyfile")
    with open(kf, encoding="utf-8") as f:
        text = f.read()
    assert "default-calendar='glassine-pim-calendar'" in text
    assert "default-address-book='glassine-pim-contacts'" in text


def _eds_env(p):
    """Activated EDS services read this person's directories."""
    keys = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "GSETTINGS_BACKEND")
    p.conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                     "UpdateActivationEnvironment", GLib.Variant("(a{ss})", ({k: p.env[k] for k in keys},)),
                     None, 0, -1, None)
    for k in keys:
        os.environ[k] = p.env[k]


def _client(p, uid):
    _eds_env(p)
    reg = EDataServer.SourceRegistry.new_sync(None)
    end = time.monotonic() + 20
    src = None
    while src is None and time.monotonic() < end:
        src = reg.ref_source(uid)
        if src is None:
            p.pump(0.2)
    assert src is not None, "EDS doesn't see the store's source"
    return ECal.Client.connect_sync(src, ECal.ClientSourceType.EVENTS, 30, None)


def test_eds_reads_and_writes_the_store(eds_person):
    p = eds_person
    ev = EVENT.format(uid="from-planner", summary="Dentist", extra=PLANNER_X)
    assert p.put("/me/calendar/from-planner.ics", ev)[0] in (201, 204)
    client = _client(p, "glassine-pim-calendar")
    ok, comps = client.get_object_list_as_comps_sync("#t", None)
    assert ok and [c.get_uid() for c in comps] == ["from-planner"]

    # an EDS client writes into the store
    comp = ICalGLib.Component.new_from_string(EVENT.format(uid="from-eds", summary="Lunch", extra=""))
    vevent = comp.get_first_component(ICalGLib.ComponentKind.VEVENT_COMPONENT)
    ok, uid = client.create_object_sync(vevent, ECal.OperationFlags.NONE, None)
    assert ok and uid == "from-eds"
    report = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
              '<d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"/></c:filter>'
              '</c:calendar-query>')
    body = p.store("REPORT", "/me/calendar/", report, {"Content-Type": "application/xml", "Depth": "1"})[2]
    assert "UID:from-eds" in body.decode() and "SUMMARY:Lunch" in body.decode()


def test_eds_edit_keeps_x_properties(eds_person):
    """Decision 0017 check 1, on the host: an edit through EDS keeps another app's X- lines."""
    p = eds_person
    ev = EVENT.format(uid="keep-x", summary="Dentist", extra=PLANNER_X + PLANNER_X_UNESCAPED)
    p.put("/me/calendar/keep-x.ics", ev)
    client = _client(p, "glassine-pim-calendar")
    ok, comp = client.get_object_sync("keep-x", None, None)
    assert ok
    comp.set_summary("Dentist, moved")
    assert client.modify_object_sync(comp, ECal.ObjModType.THIS, ECal.OperationFlags.NONE, None)
    st, _, body = p.get("/me/calendar/keep-x.ics")
    text = body.decode()
    assert "SUMMARY:Dentist\\, moved" in text or "SUMMARY:Dentist, moved" in text
    unfolded = text.replace("\r\n ", "").replace("\n ", "")
    for line in PLANNER_X.split("\r\n"):
        if line:
            assert line in unfolded, (line, text)        # valid TEXT: byte for byte
    show = [ln for ln in unfolded.splitlines() if ln.startswith("X-GLASSINE-SHOW")]
    assert [text_value(ln) for ln in show] == ["neaten=on;autograph=off"], show


def test_eds_sees_changes_at_once(eds_person):
    """Decision 0017 check 2, on the host: EDS shows another client's change without its poll."""
    p = eds_person
    client = _client(p, "glassine-pim-calendar")
    ok, view = client.get_view_sync("#t", None)
    assert ok
    seen = []
    view.connect("objects-added", lambda v, objs: seen.extend(o.get_uid() for o in objs))
    view.connect("objects-modified", lambda v, objs: seen.extend(o.get_uid() for o in objs))
    view.start()
    p.pump(1)
    t = time.monotonic()
    p.put("/me/calendar/later.ics", EVENT.format(uid="later", summary="Later", extra=""))
    assert p.pump(15, until=lambda: "later" in seen), (seen, p.read_log())
    assert time.monotonic() - t < 15
