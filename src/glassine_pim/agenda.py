# SPDX-License-Identifier: GPL-2.0-or-later
"""The entries of a span of days out of iCalendar objects: single and repeating events and open
to-dos, in the person's local time.

The store only picks the objects (its own ``expand`` fails on floating repeats and leaves out
added dates); the occurrences are worked out here."""

import datetime as dt
import io
import re

from . import ical

DAY = dt.timedelta(days=1)
MAX_STEPS = 100000      # occurrences of one series walked before giving up on it
_BIDI = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029%s]+" % _BIDI)


def clean(text, limit):
    """A title or place as one line of at most ``limit`` characters."""
    s = " ".join(_CONTROL.sub(" ", text or "").split())
    return s if len(s) <= limit else s[:limit - 1].rstrip() + "…"


def unescape(value):
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) in "nN" else m.group(1), value or "")


class Entry:
    def __init__(self, start, end, title, place="", todo=False):
        self.start, self.end = start, end   # date (all day, end after the last) or local datetime
        self.title, self.place, self.todo = title, place, todo

    @property
    def all_day(self):
        return not isinstance(self.start, dt.datetime)

    def key(self, first):
        d = self.start if self.all_day else self.start.date()
        t = dt.time() if self.all_day else self.start.time()
        return (max(d, first), self.todo, not self.all_day, t, d, self.title)


# --- times ------------------------------------------------------------------------------------

class _Zones:
    def __init__(self, text, roots):
        self.text, self.roots, self.cache = text, roots, {}

    def get(self, tzid):
        """The zone a TZID names; None for a floating time or a zone nothing knows."""
        if not tzid:
            return None
        if tzid not in self.cache:
            self.cache[tzid] = self._find(tzid)
        return self.cache[tzid]

    def _find(self, tzid):
        import zoneinfo
        parts = tzid.strip("/").split("/")
        for i in range(len(parts)):
            try:
                return zoneinfo.ZoneInfo("/".join(parts[i:]))
            except (KeyError, ValueError, OSError):
                pass
        log, roots = self.roots
        phys = ical.lines(self.text)
        for root in roots:
            for c in root.children:
                if c.name == "VTIMEZONE" and c.get("TZID") == tzid:
                    from dateutil import tz
                    block = "\n".join(phys[log[c.start][0]:log[c.end][1] + 1])
                    try:
                        return tz.tzical(io.StringIO(block)).get()
                    except ValueError:
                        return None
        return None


def _param(params, name):
    m = re.search(r'(?:^|;)%s=("[^"]*"|[^;:]*)' % name, params, re.I)
    return m.group(1).strip('"') if m else ""


def _value(text):
    """A DATE as a date, a DATE-TIME as a naive datetime, and whether it is UTC."""
    m = re.fullmatch(r"(\d{4})(\d\d)(\d\d)(?:T(\d\d)(\d\d)(\d\d)(Z?))?", text.strip())
    if not m:
        raise ValueError("not a time")
    if m.group(4) is None:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))), False
    return dt.datetime(*(int(m.group(i)) for i in range(1, 6)), min(int(m.group(6)), 59)), m.group(7) == "Z"


class _Time:
    """A moment as written: its wall clock and the zone that clock is in (None: the person's)."""

    def __init__(self, wall, zone):
        self.wall, self.zone = wall, zone

    @property
    def is_date(self):
        return not isinstance(self.wall, dt.datetime)

    def local(self, wall=None):
        """``wall`` (this moment's own by default) as the person's date or local datetime."""
        wall = self.wall if wall is None else wall
        if not isinstance(wall, dt.datetime):
            return wall
        aware = wall.replace(tzinfo=self.zone) if self.zone else wall
        return aware.astimezone().replace(tzinfo=None)

    def wall_of(self, other):
        """Another moment on this one's clock (for RECURRENCE-ID, EXDATE, UNTIL)."""
        if other.is_date:
            return other.wall if self.is_date else dt.datetime.combine(other.wall, self.wall.time())
        if self.is_date:
            return other.wall.date()
        if other.zone is self.zone or other.zone is None:
            return other.wall
        aware = other.wall.replace(tzinfo=other.zone)
        if self.zone:
            return aware.astimezone(self.zone).replace(tzinfo=None)
        return aware.astimezone().replace(tzinfo=None)


def _times(params, value, zones):
    out = []
    for part in value.split(","):
        part = part.split("/")[0]       # a PERIOD's start
        if not part.strip():
            continue
        wall, utc = _value(part)
        zone = dt.timezone.utc if utc else zones.get(_param(params, "TZID"))
        out.append(_Time(wall, zone if isinstance(wall, dt.datetime) else None))
    return out


def _duration(value):
    m = re.fullmatch(r"\+?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value.strip())
    if not m:
        return dt.timedelta()
    w, d, h, mi, s = (int(x or 0) for x in m.groups())
    return dt.timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


class _Part:
    """One VEVENT or VTODO: the series, or one occurrence of it changed."""

    def __init__(self, comp, zones):
        props = {}
        for _, name, params, value in comp.props:
            props.setdefault(name, []).append((params, value))
        self.props, self.kind = props, comp.name
        get = lambda n: _times(*props[n][0], zones)[0] if n in props else None   # noqa: E731
        self.start = get("DTSTART")
        due = get("DUE") if comp.name == "VTODO" else None
        end = get("DTEND") if comp.name == "VEVENT" else due
        if comp.name == "VTODO" and self.start is None:
            self.start = due
        self.has_due = due is not None or (comp.name == "VTODO" and "DURATION" in props)
        self.length = dt.timedelta()
        if self.start is not None:
            if end is not None:
                if self.start.is_date:
                    self.length = self.start.wall_of(end) - self.start.wall
                else:
                    self.length = _instant(end) - _instant(self.start)
            elif "DURATION" in props:
                self.length = _duration(props["DURATION"][0][1])
            elif self.start.is_date and comp.name == "VEVENT":
                self.length = DAY
        self.length = max(self.length, dt.timedelta())
        self.rid = get("RECURRENCE-ID")
        self.following = self.rid is not None and _param(props["RECURRENCE-ID"][0][0], "RANGE").upper() == \
            "THISANDFUTURE"

    def value(self, name):
        return self.props[name][0][1] if name in self.props else ""

    def open(self):
        status = self.value("STATUS").upper()
        if status == "CANCELLED":
            return False
        return self.kind != "VTODO" or (status != "COMPLETED" and "COMPLETED" not in self.props)

    def entry(self, start):
        """This part's entry for an occurrence starting at ``start`` (a _Time)."""
        title = clean(unescape(self.value("SUMMARY")), 80)
        if not title:
            title = "(handwritten, not read yet)" if "X-GLASSINE-INK" in self.props else "(no title)"
        a = start.local()
        if start.is_date:
            b = a + self.length
        else:
            b = start.local((_instant(start) + self.length).astimezone(start.zone).replace(tzinfo=None)
                            if start.zone else start.wall + self.length)
        if self.kind == "VTODO":
            return Entry(b, b, title, todo=True)
        return Entry(a, b, title, clean(unescape(self.value("LOCATION")), 60))


def _instant(t):
    """A moment (a _Time with a clock) as an aware datetime."""
    wall = t.wall if isinstance(t.wall, dt.datetime) else dt.datetime.combine(t.wall, dt.time())
    return wall.replace(tzinfo=t.zone) if t.zone else wall.astimezone()


def _overlaps(e, first, last):
    if e.all_day:
        if e.todo:
            return first <= e.start <= last
        return e.start <= last and max(e.end, e.start + DAY) > first
    lo, hi = dt.datetime.combine(first, dt.time()), dt.datetime.combine(last + DAY, dt.time())
    if e.todo:
        return lo <= e.start < hi
    return e.start < hi and (e.end > lo or e.start >= lo)


# --- series -----------------------------------------------------------------------------------

def _rule_starts(master, rule, lo, hi):
    """The wall clocks a rule gives from ``lo`` to ``hi`` (datetimes on the series' clock)."""
    from dateutil import rrule
    start = master.start
    first = start.wall if not start.is_date else dt.datetime.combine(start.wall, dt.time())
    fields = dict(p.split("=", 1) for p in rule.upper().split(";") if "=" in p)
    if fields.get("FREQ") in ("SECONDLY", "MINUTELY"):
        return []
    if "UNTIL" in fields:
        wall, utc = _value(fields["UNTIL"])
        if not isinstance(wall, dt.datetime):
            wall = dt.datetime.combine(wall, dt.time(23, 59, 59))
        elif utc and not start.is_date:
            wall = start.wall_of(_Time(wall, dt.timezone.utc))
        fields["UNTIL"] = wall.strftime("%Y%m%dT%H%M%S")
    out = []
    made = rrule.rrulestr(";".join("%s=%s" % kv for kv in fields.items()), dtstart=first)
    for n, at in enumerate(made):
        if at > hi or n > MAX_STEPS:
            break
        if at >= lo:
            out.append(at.date() if start.is_date else at)
    return out


def _series(master, changed, zones, first, last):
    """The entries of a repeating item: ``changed`` are its parts with a RECURRENCE-ID."""
    start = master.start
    pad = master.length + 2 * DAY
    lo = dt.datetime.combine(first, dt.time()) - pad
    hi = dt.datetime.combine(last + 3 * DAY, dt.time())
    starts = set()
    for _, rule in master.props.get("RRULE", []):
        starts.update(_rule_starts(master, rule, lo, hi))
    edge = (lambda w: dt.datetime.combine(w, dt.time())) if start.is_date else (lambda w: w)
    if lo <= edge(start.wall) <= hi:
        starts.add(start.wall)          # DTSTART is an occurrence whatever the rule says
    for params, value in master.props.get("RDATE", []):
        starts.update(w for w in (start.wall_of(t) for t in _times(params, value, zones)) if lo <= edge(w) <= hi)
    for params, value in master.props.get("EXDATE", []):
        starts.difference_update(start.wall_of(t) for t in _times(params, value, zones))
    replaced = {start.wall_of(p.rid) for p in changed}
    following = sorted((p for p in changed if p.following and p.start is not None),
                       key=lambda p: start.wall_of(p.rid))
    out = []
    for wall in starts - replaced:
        part, at = master, _Time(wall, start.zone)
        for p in following:             # "this and following": moved and renamed from there on
            since = start.wall_of(p.rid)
            if wall > since:
                part = p
                at = _Time(wall + (start.wall_of(p.start) - since), start.zone)
        if part.open():
            out.append(part.entry(at))
    return out


def entries(text, first, last):
    """The entries of one calendar object on the days ``first`` to ``last``: events, and open
    to-dos due then."""
    log, roots = ical.parse(text)
    zones = _Zones(text, (log, roots))
    parts = []
    for root in roots:
        for c in root.children:
            if c.name in ("VEVENT", "VTODO"):
                p = _Part(c, zones)
                if p.value("X-GLASSINE-KIND") != "habit":
                    parts.append(p)
    changed = [p for p in parts if p.rid is not None]
    out = []
    for p in parts:
        if p.start is None:
            continue
        if p.rid is None and ("RRULE" in p.props or "RDATE" in p.props):
            out += _series(p, changed, zones, first, last)
        elif p.open():
            out.append(p.entry(p.start))
    # a to-do without a due date is not due on any day
    if parts and parts[0].kind == "VTODO" and not any(p.has_due for p in parts):
        return []
    return [e for e in out if _overlaps(e, first, last)]
