# SPDX-License-Identifier: GPL-2.0-or-later
"""The calendar's tools for the assistant (/usr/libexec/glassine-pim/tools): one JSON request on
stdin, one JSON answer on stdout, and it ends. It is a client of the store like any app: it asks
org.glassine.Pim1 where the store is and speaks CalDAV to it. Nothing is printed or logged
besides the answer. What the person is asked is in the device's language, what the model is told in
English."""

import base64
import datetime as dt
import http.client
import json
import os
import re
import signal
import sys
import urllib.parse
import uuid
import xml.etree.ElementTree as ET

from gi.repository import Gio, GLib

from . import agenda, when
from .when import DAY, day_text

NAME, PATH = "org.glassine.Pim1", "/org/glassine/Pim1"
DEADLINE = 13           # seconds; the contract gives 15
TIMEOUT = 8
SHOWN = 20
CALDAV = "urn:ietf:params:xml:ns:caldav"


# what the person is asked, by language: with a calendar's name and without, and its parts
ASKED = {
    "en": {"add": "Add “%s” on %s", "in": " in “%s”", "span": "%s to %s", "all day": "%s, all day"},
    "de": {"add": "„%s“ eintragen: %s", "in": ", in „%s“", "span": "%s bis %s", "all day": "%s, ganztägig",
           "days": ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"),
           "months": ("Jan.", "Feb.", "März", "Apr.", "Mai", "Juni", "Juli", "Aug.", "Sept.", "Okt.", "Nov.", "Dez.")},
}


class Fail(Exception):
    """A plain sentence for the model."""


class Store:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        url, user, password = self.call("GetAccess")
        u = urllib.parse.urlsplit(url)
        self.host, self.port = u.hostname, u.port
        self.auth = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()

    def call(self, method):
        out = self.bus.call_sync(NAME, PATH, NAME + ".Store", method, None, None, Gio.DBusCallFlags.NONE,
                                 TIMEOUT * 1000, None).unpack()
        return out[0] if len(out) == 1 else out

    def request(self, method, href, body, headers):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)
        try:
            conn.request(method, urllib.parse.quote(href, safe="/:@!$&'()*+,;=~"), body.encode(),
                         dict(headers, Authorization=self.auth))
            r = conn.getresponse()
            return r.status, r.read()
        finally:
            conn.close()

    def query(self, href, component, lo, hi):
        """The text of each object in a collection with such a component between two moments."""
        more = ""
        if component == "VTODO":
            more = '<c:prop-filter name="DUE"/>'
        body = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="%s"><d:prop><c:calendar-data/>'
                '</d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="%s">'
                '<c:time-range start="%s" end="%s"/>%s</c:comp-filter></c:comp-filter></c:filter>'
                '</c:calendar-query>') % (CALDAV, component, _utc(lo), _utc(hi), more)
        status, data = self.request("REPORT", href, body, {"Content-Type": "application/xml", "Depth": "1"})
        if status != 207:
            raise Fail("The calendar couldn't be read.")
        return [e.text for e in ET.fromstring(data).iter("{%s}calendar-data" % CALDAV) if e.text]

    def entries(self, first, last):
        """Everything on the days first to last, and the number of objects that couldn't be read."""
        # two days more on both sides: whole days and floating times have no zone
        lo = dt.datetime.combine(first - 2 * DAY, dt.time())
        hi = dt.datetime.combine(last + 3 * DAY, dt.time())
        out, unread = [], 0
        for c in self.call("ListCollections"):
            if c["type"] != "calendar":
                continue
            for kind, component in (("event", "VEVENT"), ("todo", "VTODO")):
                if kind not in c["kinds"]:
                    continue
                for text in self.query(c["href"], component, lo, hi):
                    try:
                        out += agenda.entries(text, first, last)
                    except (ValueError, TypeError, OverflowError, KeyError, IndexError):
                        unread += 1
        return sorted(out, key=lambda e: e.key(first)), unread


def _utc(local):
    return local.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --- when ---------------------------------------------------------------------------------------

def _tells(w):
    return w is not None and (w.first is not None or w.start is not None or w.part is not None or w.next_only)


def said_or_argument(said, argument, now, looking, title=""):
    """The person's own words first; the model's ``when`` only if they name no time."""
    texts = [said]
    if title:           # "Sunday roast" in the title is not a day
        texts.insert(0, re.sub(re.escape(title), " ", said, flags=re.I))
    duration = None
    for text in texts:
        w = when.parse(text, now, looking)
        if _tells(w):
            return w
        if w is not None:
            duration = w.duration
            if w.repeating:
                return w
    w = when.parse(argument, now, looking)
    if w is None and looking and re.fullmatch(r"\W*(next|upcoming|nächste[rns]?|als nächstes)\W*", argument, re.I):
        w = when.When()
        w.next_only = True
    if not _tells(w):
        quoted = agenda.clean(argument, 40)
        raise Fail("I can't tell which day “%s” is." % quoted if quoted else "I need to know which day.")
    w.duration = duration or w.duration
    return w


# --- list_events --------------------------------------------------------------------------------

def _span(first, last):
    return day_text(first) if first == last else "%s to %s" % (day_text(first), day_text(last))


def _line(e):
    if e.todo:
        d = e.start if e.all_day else e.start.date()
        at = "" if e.all_day else " " + e.start.strftime("%H:%M")
        return "To do: %s (due %s%s)" % (e.title, day_text(d), at)
    if e.all_day:
        last = max(e.end - DAY, e.start)
        text = "%s, all day: %s" % (_span(e.start, last), e.title)
    elif e.end.date() == e.start.date():
        hours = e.start.strftime("%H:%M")
        if e.end > e.start:
            hours += "–" + e.end.strftime("%H:%M")
        text = "%s, %s: %s" % (day_text(e.start), hours, e.title)
    else:
        text = "%s %s to %s %s: %s" % (day_text(e.start), e.start.strftime("%H:%M"), day_text(e.end),
                                       e.end.strftime("%H:%M"), e.title)
    return text + (" (at %s)" % e.place if e.place else "")


def list_events(args, said, now):
    w = said_or_argument(said, args.get("when", ""), now, looking=True)
    store = Store()
    today = now.date()
    if w.next_only:
        for days in (31, 366, 5 * 366):
            found, _ = store.entries(today, today + days * DAY)
            coming = [e for e in found if not e.todo and (e.start >= today if e.all_day else e.start >= now)]
            if coming:
                return "Next in the calendar, after %s:\n%s" % (day_text(today), _line(coming[0]))
        return "Nothing coming up in the calendar."
    first = w.first or today
    last = w.last or first
    found, unread = store.entries(first, last)
    note = "\n%d entries couldn't be read." % unread if unread else ""
    if not found:
        return "Nothing in the calendar for %s." % _span(first, last) + note
    lines = ["Calendar for %s:" % _span(first, last)] + [_line(e) for e in found[:SHOWN]]
    if len(found) > SHOWN:
        lines.append("and %d more" % (len(found) - SHOWN))
    return "\n".join(lines) + note


# --- add_event ----------------------------------------------------------------------------------

def _calendar(store):
    """The collection a new event goes to, and its name if the person has several."""
    href = store.call("GetDefaults").get("event")
    cols = [c for c in store.call("ListCollections") if "event" in c["kinds"] and not c["read_only"]]
    for c in cols:
        if c["href"] == href:
            return href, agenda.clean(c["name"], 40) if len(cols) > 1 else ""
    raise Fail("There is no calendar that new events can go to.")


def _title(args):
    title = agenda.clean(args.get("title", ""), 200)
    if not title:
        raise Fail("The event needs a title.")
    return title


def language():
    env = next(filter(None, (os.environ.get(k) for k in ("LC_ALL", "LC_MESSAGES", "LANG"))), "")
    return re.split("[_.@]", env)[0]


def _described(start, end, words=ASKED["en"]):
    """An event's days and times in words; ``end`` of whole days is the last one."""
    def day(d):
        if "days" not in words:
            return day_text(d)
        return "%s, %d. %s %d" % (words["days"][d.weekday()], d.day, words["months"][d.month - 1], d.year)
    if not isinstance(start, dt.datetime):
        return words["all day"] % (day(start) if start == end else words["span"] % (day(start), day(end)))
    text = "%s, %s–%s" % (day(start), start.strftime("%H:%M"), end.strftime("%H:%M"))
    if end.date() != start.date():
        text += " (%s)" % day(end)
    return text


def plan(args, said, now):
    """add_event's title, start and end as the person's words mean them."""
    title = _title(args)
    w = said_or_argument(said, args.get("when", ""), now, looking=False, title=title)
    if w.first is None and w.start is not None:
        # "um halb zehn" after a day was said earlier: only the model has seen that day
        try:
            earlier = when.parse(args.get("when", ""), now, False)
        except when.Unclear:
            earlier = None
        if earlier is not None and earlier.scope in (None, "day") and not earlier.repeating:
            w.first, w.last = earlier.first, earlier.last
    if w.repeating:
        raise Fail("I can only add a single event, not a repeating one.")
    if w.next_only:
        raise Fail("I need a day and a time for the new event.")
    if w.first is None and w.start is None:
        raise Fail("I need to know which day.")
    today = now.date()
    first = w.first or today
    last = w.last or first
    if w.scope in ("week", "month"):
        raise Fail("Which day of that %s should it be?" % w.scope)
    if w.start is None:
        if w.duration or w.part:
            raise Fail("What time should it start?")
        if first < today and w.scope != "weekend":
            raise Fail("%s has already passed. Which day?" % day_text(first))
        if (last - first).days >= 31:
            raise Fail("That is too long for one event.")
        return title, first, last
    if first != last:
        raise Fail("Which day should it start at that time?")
    start = dt.datetime.combine(first, w.start)
    if start < now:
        raise Fail("%s on %s has already passed. Which day or time?" % (start.strftime("%H:%M"), day_text(first)))
    if w.end is not None:
        end = dt.datetime.combine(first if w.end > w.start else first + DAY, w.end)
    else:
        end = start + (w.duration or dt.timedelta(hours=1))
    if not start < end <= start + 31 * DAY:
        raise Fail("I can't tell how long it takes.")
    return title, start, end


def prepare_add(args, said, now):
    title, start, end = plan(args, said, now)
    _, name = _calendar(Store())
    timed = isinstance(start, dt.datetime)
    iso = (lambda d: d.strftime("%Y-%m-%dT%H:%M")) if timed else (lambda d: d.isoformat())
    words = ASKED.get(language(), ASKED["en"])
    summary = words["add"] % (title, _described(start, end, words)) + (words["in"] % name if name else "")
    return {"ok": True, "summary": summary, "arguments": {"title": title, "when": iso(start), "end": iso(end)}}


def resolved(args, now):
    """``run``'s arguments, which must be the ones ``prepare`` gave."""
    unclear = Fail("The event's time hasn't been worked out, so nothing was added.")
    a, b = args.get("when"), args.get("end")
    if not isinstance(a, str) or not isinstance(b, str):
        raise unclear
    timed = r"\d{4}-\d\d-\d\dT\d\d:\d\d"
    whole = r"\d{4}-\d\d-\d\d"
    try:
        if re.fullmatch(timed, a) and re.fullmatch(timed, b):
            start, end = dt.datetime.fromisoformat(a), dt.datetime.fromisoformat(b)
            ok, past = start < end <= start + 31 * DAY, end < now - dt.timedelta(hours=1)
        elif re.fullmatch(whole, a) and re.fullmatch(whole, b):
            start, end = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
            ok, past = start <= end < start + 31 * DAY, end < now.date()
        else:
            raise unclear
    except ValueError:
        raise unclear from None
    if not ok:
        raise unclear
    if past:
        raise Fail("That time has already passed, so nothing was added.")
    return _title(args), start, end


def _text(value):
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def _fold(line):
    """RFC 5545 3.1: lines of at most 75 octets, no character split."""
    out, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode())
        if size + n > 75:
            out.append(cur)
            cur, size = " ", 1
        cur, size = cur + ch, size + n
    return "\r\n".join(out + [cur])


def event_text(uid, title, start, end):
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if isinstance(start, dt.datetime):
        times = ["DTSTART:" + _utc(start), "DTEND:" + _utc(end)]
    else:
        times = ["DTSTART;VALUE=DATE:" + start.strftime("%Y%m%d"),
                 "DTEND;VALUE=DATE:" + (end + DAY).strftime("%Y%m%d")]
    lines = (["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//GlassineOS//assistant tools//EN", "BEGIN:VEVENT",
              "UID:" + uid, "DTSTAMP:" + stamp, "CREATED:" + stamp] + times +
             ["SUMMARY:" + _text(title), "END:VEVENT", "END:VCALENDAR"])
    return "".join(_fold(ln) + "\r\n" for ln in lines)


def run_add(args, now):
    title, start, end = resolved(args, now)
    store = Store()
    href, name = _calendar(store)
    uid = str(uuid.uuid4())
    status, _ = store.request("PUT", "%s%s.ics" % (href, uid), event_text(uid, title, start, end),
                              {"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
    if status not in (201, 204):
        raise Fail("The calendar didn't take the event.")
    return "Added “%s” on %s%s." % (title, _described(start, end), " in “%s”" % name if name else "")


# --- the program ----------------------------------------------------------------------------------

def handle(request, now):
    if not isinstance(request, dict) or request.get("version") != 1:
        raise Fail("This request isn't one the calendar understands.")
    op, tool, args, said = (request.get(k) for k in ("op", "tool", "arguments", "said"))
    said = said if isinstance(said, str) else ""
    if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
        raise Fail("The arguments are missing or wrong.")
    if tool == "list_events" and op == "run":
        return {"ok": True, "result": list_events(args, said, now)}
    if tool == "add_event" and op == "prepare":
        return prepare_add(args, said, now)
    if tool == "add_event" and op == "run":
        return {"ok": True, "result": run_add(args, now)}
    raise Fail("The calendar has no such tool.")


def _late(*_):
    raise Fail("The calendar took too long to answer.")


def main():
    signal.signal(signal.SIGALRM, _late)
    signal.alarm(DEADLINE)
    try:
        try:
            request = json.loads(sys.stdin.buffer.read(65536))
        except ValueError:
            raise Fail("This request isn't one the calendar understands.") from None
        answer = handle(request, dt.datetime.now())
    except (Fail, when.Unclear) as e:
        answer = {"ok": False, "error": str(e)}
    except (GLib.Error, OSError, http.client.HTTPException):
        answer = {"ok": False, "error": "The calendar isn't available right now."}
    except Exception:  # noqa: BLE001 -- an answer, and nothing about the person on stderr
        answer = {"ok": False, "error": "The calendar couldn't do that."}
    signal.alarm(0)
    sys.stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
    return 0
