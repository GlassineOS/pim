# SPDX-License-Identifier: GPL-2.0-or-later
"""The calendar's tools for the assistant against the real store: what list_events shows,
what add_event asks and writes, and the program's protocol (docs/tools.md, version 1)."""

import base64
import datetime as dt
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse

import pytest

from conftest import ROOT
from glassine_pim import tools

NOW = dt.datetime(2026, 10, 19, 10, 0)     # a Monday, a week before the clocks change
CAL = "/me/calendar/"

BERLIN = """BEGIN:VTIMEZONE
TZID:%s
BEGIN:DAYLIGHT
TZOFFSETFROM:+0100
TZOFFSETTO:+0200
DTSTART:19700329T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU
END:DAYLIGHT
BEGIN:STANDARD
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
DTSTART:19701025T030000
RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU
END:STANDARD
END:VTIMEZONE
"""


@pytest.fixture(autouse=True)
def berlin(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def put(p, uid, *components, cal=CAL, zone=""):
    """An object of (name, "lines") components."""
    text = "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//GlassineOS//test//EN\n" + zone
    for name, body in components:
        text += "BEGIN:%s\nUID:%s\nDTSTAMP:20260101T000000Z\n%s\nEND:%s\n" % (name, uid, body.strip(), name)
    st, _, b = p.put("%s%s.ics" % (cal, uid), (text + "END:VCALENDAR\n").replace("\n", "\r\n"))
    assert st in (201, 204), (st, b)


def event(p, uid, body, **kw):
    put(p, uid, ("VEVENT", body), **kw)


def ask(tool="list_events", op="run", arguments=None, said="", now=NOW):
    try:
        return tools.handle({"version": 1, "op": op, "tool": tool, "arguments": arguments or {}, "said": said}, now)
    except (tools.Fail, tools.when.Unclear) as e:
        return {"ok": False, "error": str(e)}


def listed(when, **kw):
    out = ask(arguments={"when": when}, **kw)
    assert out["ok"], out
    return out["result"].split("\n")


def test_empty(person):
    assert listed("today") == ["Nothing in the calendar for Mon 19 Oct 2026."]
    assert listed("this week") == ["Nothing in the calendar for Mon 19 Oct 2026 to Sun 25 Oct 2026."]
    assert listed("next appointment") == ["Nothing coming up in the calendar."]


def test_events_of_a_day(person):
    event(person, "a", "DTSTART:20261020T073000Z\nDTEND:20261020T083000Z\nSUMMARY:Zahnarzt\nLOCATION:Praxis\\, 2. Stock")
    event(person, "b", "DTSTART;VALUE=DATE:20261020\nSUMMARY:Holiday")
    event(person, "c", "DTSTART;VALUE=DATE:20261018\nDTEND;VALUE=DATE:20261022\nSUMMARY:Trip")
    event(person, "d", "DTSTART:20261020T180000\nDURATION:PT2H\nSUMMARY:Floating dinner")
    event(person, "e", "DTSTART:20261020T230000\nDTEND:20261021T010000\nSUMMARY:Late")
    event(person, "f", "DTSTART:20261021T000000\nSUMMARY:The day after")
    event(person, "g", "DTSTART:20261019T200000\nDTEND:20261020T000000\nSUMMARY:Ends at midnight")
    event(person, "h", "DTSTART:20261020T120000\nSTATUS:CANCELLED\nSUMMARY:Cancelled")
    assert listed("tomorrow") == [
        "Calendar for Tue 20 Oct 2026:",
        "Sun 18 Oct 2026 to Wed 21 Oct 2026, all day: Trip",
        "Tue 20 Oct 2026, all day: Holiday",
        "Tue 20 Oct 2026, 09:30–10:30: Zahnarzt (at Praxis, 2. Stock)",
        "Tue 20 Oct 2026, 18:00–20:00: Floating dinner",
        "Tue 20 Oct 2026 23:00 to Wed 21 Oct 2026 01:00: Late",
    ]


def test_weekly_series_in_its_zone(person):
    """Across the change of the clocks, with an exception, a moved and a cancelled occurrence."""
    z = BERLIN % "Europe/Berlin"
    put(person, "w",
        ("VEVENT", "DTSTART;TZID=Europe/Berlin:20261005T090000\nDTEND;TZID=Europe/Berlin:20261005T100000\n"
                   "RRULE:FREQ=WEEKLY\nEXDATE;TZID=Europe/Berlin:20261102T090000\nSUMMARY:Weekly"),
        ("VEVENT", "RECURRENCE-ID;TZID=Europe/Berlin:20261109T090000\n"
                   "DTSTART;TZID=Europe/Berlin:20261110T150000\nDTEND;TZID=Europe/Berlin:20261110T160000\n"
                   "SUMMARY:Moved"),
        ("VEVENT", "RECURRENCE-ID:20261116T080000Z\nDTSTART;TZID=Europe/Berlin:20261116T090000\n"
                   "STATUS:CANCELLED\nSUMMARY:Off"), zone=z)
    assert listed("today")[1:] == ["Mon 19 Oct 2026, 09:00–10:00: Weekly"]
    assert listed("26.10.")[1:] == ["Mon 26 Oct 2026, 09:00–10:00: Weekly"]
    assert listed("2.11.") == ["Nothing in the calendar for Mon 2 Nov 2026."]
    assert listed("9.11.") == ["Nothing in the calendar for Mon 9 Nov 2026."]
    assert listed("10.11.")[1:] == ["Tue 10 Nov 2026, 15:00–16:00: Moved"]
    assert listed("16.11.") == ["Nothing in the calendar for Mon 16 Nov 2026."]
    assert listed("23.11.")[1:] == ["Mon 23 Nov 2026, 09:00–10:00: Weekly"]


def test_other_series(person):
    # UTC: the local hour changes with the clocks
    event(person, "utc", "DTSTART:20261012T120000Z\nRRULE:FREQ=WEEKLY;UNTIL=20261102T120000Z\nSUMMARY:UTC")
    # floating, with an end date that has no zone either
    event(person, "fl", "DTSTART:20261001T233000\nDURATION:PT15M\nRRULE:FREQ=DAILY;UNTIL=20261027T233000\n"
                        "SUMMARY:Floating")
    event(person, "m", "DTSTART;VALUE=DATE:20250101\nRRULE:FREQ=MONTHLY\nEXDATE;VALUE=DATE:20261101\n"
                       "SUMMARY:Monthly")
    event(person, "rd", "DTSTART:20260101T080000Z\nRDATE:20261027T080000Z\nSUMMARY:Added date")
    assert listed("26.10.")[1:] == ["Mon 26 Oct 2026, 13:00: UTC", "Mon 26 Oct 2026, 23:30–23:45: Floating"]
    assert listed("27.10.")[1:] == ["Tue 27 Oct 2026, 09:00: Added date",
                                    "Tue 27 Oct 2026, 23:30–23:45: Floating"]
    assert listed("28.10.") == ["Nothing in the calendar for Wed 28 Oct 2026."]
    assert listed("9.11.") == ["Nothing in the calendar for Mon 9 Nov 2026."]
    assert listed("1.11.") == ["Nothing in the calendar for Sun 1 Nov 2026."]
    assert listed("1.12.")[1:] == ["Tue 1 Dec 2026, all day: Monthly"]


def test_moved_into_the_day_and_this_and_following(person):
    put(person, "in", ("VEVENT", "DTSTART:20260301T100000Z\nRRULE:FREQ=DAILY;COUNT=3\nSUMMARY:Old"),
        ("VEVENT", "RECURRENCE-ID:20260302T100000Z\nDTSTART:20261104T100000Z\nSUMMARY:Moved in"))
    put(person, "taf", ("VEVENT", "DTSTART:20261001T080000Z\nDTEND:20261001T090000Z\nRRULE:FREQ=WEEKLY\n"
                                  "SUMMARY:Class"),
        ("VEVENT", "RECURRENCE-ID;RANGE=THISANDFUTURE:20261029T080000Z\nDTSTART:20261029T120000Z\n"
                   "DTEND:20261029T130000Z\nSUMMARY:Later class"))
    assert listed("4.11.")[1:] == ["Wed 4 Nov 2026, 11:00: Moved in"]
    assert listed("22.10.")[1:] == ["Thu 22 Oct 2026, 10:00–11:00: Class"]
    assert listed("5.11.")[1:] == ["Thu 5 Nov 2026, 13:00–14:00: Later class"]


def test_zones_by_other_names(person):
    event(person, "v", "DTSTART;TZID=My own zone:20261020T090000\nSUMMARY:Own zone",
          zone=BERLIN % "My own zone")
    event(person, "p", "DTSTART;TZID=/vendor.example/Asia/Tokyo:20261020T190000\nSUMMARY:Prefixed")
    assert listed("tomorrow")[1:] == ["Tue 20 Oct 2026, 09:00: Own zone", "Tue 20 Oct 2026, 12:00: Prefixed"]


def test_titles_are_data(person):
    event(person, "h", "DTSTART:20261020T070000Z\nX-GLASSINE-KIND:event\nX-GLASSINE-INK:QUJD")
    event(person, "n", "DTSTART:20261020T080000Z\nSUMMARY:Two\\nlines\\, and\ttab\u202e " + "x" * 200)
    event(person, "u", "DTSTART:20261020T090000Z")
    lines = listed("tomorrow")[1:]
    assert lines[0] == "Tue 20 Oct 2026, 09:00: (handwritten, not read yet)"
    title = lines[1].split(": ", 1)[1]
    assert title.startswith("Two lines, and tab x") and len(title) == 80 and title.endswith("…")
    assert lines[2] == "Tue 20 Oct 2026, 11:00: (no title)" and len(lines) == 3


def test_todos(person):
    todo = lambda uid, body: put(person, uid, ("VTODO", body))     # noqa: E731
    todo("t1", "DUE;VALUE=DATE:20261020\nSUMMARY:Buy milk")
    todo("t2", "DUE:20261020T150000Z\nSUMMARY:Call back")
    todo("t3", "DUE;VALUE=DATE:20261020\nSTATUS:COMPLETED\nCOMPLETED:20261019T000000Z\nSUMMARY:Done")
    todo("t4", "SUMMARY:No date")
    todo("t5", "DUE;VALUE=DATE:20261021\nSUMMARY:Another day")
    todo("t6", "DUE;VALUE=DATE:20261020\nX-GLASSINE-KIND:habit\nSUMMARY:Habit")
    # a repeating one whose first occurrence is done
    put(person, "r", ("VTODO", "DTSTART;VALUE=DATE:20261013\nDUE;VALUE=DATE:20261013\nRRULE:FREQ=WEEKLY\n"
                               "SUMMARY:Water plants"),
        ("VTODO", "RECURRENCE-ID;VALUE=DATE:20261013\nDTSTART;VALUE=DATE:20261013\n"
                  "DUE;VALUE=DATE:20261013\nSTATUS:COMPLETED\nCOMPLETED:20261013T100000Z\nSUMMARY:Water plants"))
    assert listed("tomorrow") == [
        "Calendar for Tue 20 Oct 2026:",
        "To do: Buy milk (due Tue 20 Oct 2026)",
        "To do: Water plants (due Tue 20 Oct 2026)",
        "To do: Call back (due Tue 20 Oct 2026 17:00)",
    ]
    assert listed("13.10.2026") == ["Nothing in the calendar for Tue 13 Oct 2026."]


def test_several_calendars_and_more_than_shown(person):
    assert person.store("MKCALENDAR", "/me/work/")[0] == 201
    for i in range(25):
        event(person, "e%d" % i, "DTSTART:20261020T%02d0000Z\nSUMMARY:Entry %02d" % (i % 20, i),
              cal="/me/work/" if i % 2 else CAL)
    lines = listed("tomorrow")
    assert len(lines) == 22 and lines[-1] == "and 5 more"
    assert lines[1] == "Tue 20 Oct 2026, 02:00: Entry 00" and lines[2] == "Tue 20 Oct 2026, 02:00: Entry 20"
    assert len("\n".join(lines)) < 4000


def test_next_appointment(person):
    event(person, "past", "DTSTART:20261019T060000Z\nSUMMARY:Earlier today")
    event(person, "far", "DTSTART:20290110T090000Z\nSUMMARY:Far away")
    assert listed("", said="Wann ist mein nächster Termin?")[1] == "Wed 10 Jan 2029, 10:00: Far away"
    put(person, "t", ("VTODO", "DUE;VALUE=DATE:20261020\nSUMMARY:Not an appointment"))
    event(person, "soon", "DTSTART:20261023T090000Z\nSUMMARY:Soon")
    assert listed("next appointment")[1] == "Fri 23 Oct 2026, 11:00: Soon"
    assert listed("next")[1] == "Fri 23 Oct 2026, 11:00: Soon"


def test_the_persons_words_count(person):
    event(person, "a", "DTSTART;VALUE=DATE:20261022\nSUMMARY:Thursday")
    assert listed("tomorrow", said="What is on Thursday?")[0] == "Calendar for Thu 22 Oct 2026:"
    assert listed("Thursday", said="And then?")[0] == "Calendar for Thu 22 Oct 2026:"


@pytest.mark.parametrize("when", ["", "soon", "today or tomorrow"])
def test_unclear_period(person, when):
    out = ask(arguments={"when": when})
    assert out["ok"] is False and out["error"].endswith((".", "?"))


def stored(p, title):
    """The text of the stored event with this title."""
    root = os.path.join(p.env["XDG_DATA_HOME"], "glassine-pim", "store", "collection-root", "me")
    for d, _, files in os.walk(root):
        for f in files:
            if f.endswith(".ics") and ".Radicale" not in d:
                with open(os.path.join(d, f), encoding="utf-8", newline="") as fh:
                    text = fh.read()
                if "SUMMARY:" + title in text.replace("\r\n ", ""):
                    return d, text
    return None


def add(title, when, said="", now=NOW):
    return ask("add_event", "prepare", {"title": title, "when": when}, said, now)


def test_add_uses_the_persons_time(person):
    """The model turned "halb zehn" into 10:30."""
    out = add("Zahnarzt", "tomorrow at 10:30", "Trag morgen um halb zehn den Zahnarzt ein")
    assert out == {"ok": True, "summary": "Add “Zahnarzt” on Tue 20 Oct 2026, 09:30–10:30",
                   "arguments": {"title": "Zahnarzt", "when": "2026-10-20T09:30", "end": "2026-10-20T10:30"}}
    assert stored(person, "Zahnarzt") is None       # prepare changes nothing
    run = ask("add_event", "run", out["arguments"])
    assert run == {"ok": True, "result": "Added “Zahnarzt” on Tue 20 Oct 2026, 09:30–10:30."}
    d, text = stored(person, "Zahnarzt")
    assert d.endswith("calendar")
    assert "DTSTART:20261020T073000Z\r\nDTEND:20261020T083000Z\r\n" in text
    assert listed("tomorrow")[1:] == ["Tue 20 Oct 2026, 09:30–10:30: Zahnarzt"]


def test_add_all_day_and_ranges(person):
    out = add("Holiday", "Monday to Wednesday", "")
    assert out["summary"] == "Add “Holiday” on Mon 19 Oct 2026 to Wed 21 Oct 2026, all day"
    assert ask("add_event", "run", out["arguments"])["ok"]
    assert "DTSTART;VALUE=DATE:20261019\r\nDTEND;VALUE=DATE:20261022\r\n" in stored(person, "Holiday")[1]
    out = add("Sunday roast", "on Friday", "add Sunday roast on Friday")
    assert out["summary"] == "Add “Sunday roast” on Fri 23 Oct 2026, all day"
    out = add("Night shift", "", "morgen von 22 bis 1 Uhr")
    assert out["summary"] == "Add “Night shift” on Tue 20 Oct 2026, 22:00–01:00 (Wed 21 Oct 2026)"
    out = add("Run", "tomorrow at 7am for 45 minutes")
    assert out["summary"] == "Add “Run” on Tue 20 Oct 2026, 07:00–07:45"


def test_the_person_is_asked_in_the_devices_language(person, monkeypatch):
    def summary(when):
        return ask("add_event", "prepare", {"title": "Zahnarzt", "when": when})["summary"]
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert summary("morgen um halb zehn") == "„Zahnarzt“ eintragen: Di, 20. Okt. 2026, 09:30–10:30"
    assert summary("morgen 22 bis 1 Uhr") == "„Zahnarzt“ eintragen: Di, 20. Okt. 2026, 22:00–01:00 (Mi, 21. Okt. 2026)"
    assert summary("am Freitag") == "„Zahnarzt“ eintragen: Fr, 23. Okt. 2026, ganztägig"
    # the model is told the same in English
    out = ask("add_event", "prepare", {"title": "Zahnarzt", "when": "am Freitag"})
    assert ask("add_event", "run", out["arguments"])["result"] == "Added “Zahnarzt” on Fri 23 Oct 2026, all day."
    monkeypatch.setenv("LANG", "fr_FR.UTF-8")
    assert summary("am Freitag") == "Add “Zahnarzt” on Fri 23 Oct 2026, all day"


def test_add_long_title_is_escaped_and_folded(person):
    title = "Essen; mit Ärger, und \\ " + "ü" * 80
    out = add(title, "tomorrow at 12")
    assert ask("add_event", "run", out["arguments"])["ok"]
    _, text = stored(person, "Essen")
    assert all(len(ln.encode()) <= 75 for ln in text.split("\r\n"))
    assert "Essen\\; mit Ärger\\, und \\\\ ü" in text.replace("\r\n ", "")
    assert listed("tomorrow")[1].endswith(": " + title[:79].rstrip() + "…")


def test_add_names_the_calendar_only_among_several(person):
    assert person.store("MKCALENDAR", "/me/work/")[0] == 201
    person.call("Store", "SetDefault", "ss", "event", "/me/work/")
    out = add("Meeting", "tomorrow at 9")
    assert out["summary"].startswith("Add “Meeting” on Tue 20 Oct 2026, 09:00–10:00 in “")
    assert ask("add_event", "run", out["arguments"])["ok"]
    assert stored(person, "Meeting")[0].endswith("work")


@pytest.mark.parametrize("when,words", [
    ("today at 9am", "already passed"), ("yesterday", "already passed"), ("1.10.2026", "already passed"),
    ("last Friday at 3", "already passed"), ("soon", "can't tell"), ("next week", "Which day of that week"),
    ("every Monday at 9", "not a repeating"), ("next appointment", "day and a time"),
    ("tomorrow for two hours", "What time should it start"), ("heute Abend", "What time should it start"),
    ("morgen früh", "What time should it start"), ("today or tomorrow", "which day"),
])
def test_add_refuses(person, when, words):
    out = add("Thing", when)
    assert out["ok"] is False and words in out["error"], out


def test_add_weekday_already_past_is_next_week(person):
    assert add("Gym", "Monday at 9am")["arguments"]["when"] == "2026-10-26T09:00"


def test_add_takes_a_day_said_earlier_from_the_model(person):
    now = dt.datetime(2026, 10, 19, 14, 0)
    for argument, start in (("morgen um halb zehn", "2026-10-20T09:30"), ("am Freitag", "2026-10-23T09:30")):
        out = ask("add_event", "prepare", {"title": "Zahnarzt", "when": argument}, said="um halb zehn", now=now)
        assert out["ok"] and out["arguments"]["when"] == start, out
    # a period or a series is no day, and the person's own day wins
    out = ask("add_event", "prepare", {"title": "Zahnarzt", "when": "nächste Woche"}, said="um 16 Uhr", now=now)
    assert out["arguments"]["when"] == "2026-10-19T16:00", out
    out = ask("add_event", "prepare", {"title": "Zahnarzt", "when": "am Freitag"}, said="morgen um 16 Uhr", now=now)
    assert out["arguments"]["when"] == "2026-10-20T16:00", out


def test_add_needs_a_title(person):
    assert add(" \n ", "tomorrow")["ok"] is False


@pytest.mark.parametrize("arguments", [
    {"title": "T", "when": "tomorrow at 9"},
    {"title": "T", "when": "2026-10-20T09:00"},
    {"title": "T", "when": "2026-10-20T09:00", "end": "2026-10-20T08:00"},
    {"title": "T", "when": "2026-10-20", "end": "2026-10-20T08:00"},
    {"title": "T", "when": "2026-13-20", "end": "2026-13-20"},
    {"title": "T", "when": "2025-10-20T09:00", "end": "2025-10-20T10:00"},
    {"title": "T", "when": "2026-10-20", "end": "2027-10-20"},
    {"title": "", "when": "2026-10-20", "end": "2026-10-20"},
])
def test_run_does_not_guess(person, arguments):
    out = ask("add_event", "run", arguments, said="tomorrow at 9")
    assert out["ok"] is False and out["error"].endswith("."), out
    assert not person.call("Store", "ListCollections")[0]["count"]


# --- proposals ------------------------------------------------------------------------------------

MARK = "0123456789abcdef0123456789abcdef"
LUNCH = {"title": "Lunch", "start": "2026-10-20T12:00+02:00"}


def call(**request):
    try:
        return tools.handle(dict({"version": 1, "tool": "add_event"}, **request), NOW)
    except tools.Fail as e:
        return dict({"ok": False, "error": str(e)}, **({"stale": True} if isinstance(e, tools.Stale) else {}))


def planned(fields, sender="person"):
    return call(op="plan", fields=fields, **{"from": sender})


def do(plan, mark=MARK):
    return call(op="do", plan=plan, mark=mark)


def count(person):
    return sum(c["count"] for c in person.call("Store", "ListCollections"))


def test_proposal_is_planned_and_done_once(person):
    out = planned(LUNCH)
    assert out == {"ok": True, "summary": "Add on Tue 20 Oct 2026, 12:00–13:00: “Lunch”",
                   "plan": {"title": "Lunch", "start": "2026-10-20T10:00Z", "end": "2026-10-20T11:00Z",
                            "calendar": CAL, "from": "person"}}
    assert count(person) == 0
    for _ in range(3):
        assert do(out["plan"]) == {"ok": True}
    assert count(person) == 1
    text = stored(person, "Lunch")[1]
    assert "DTSTART:20261020T100000Z\r\nDTEND:20261020T110000Z\r\n" in text
    assert "X-GLASSINE-PROPOSED:TRUE\r\n" in text
    assert listed("tomorrow")[1:] == ["Tue 20 Oct 2026, 12:00–13:00: Lunch"]
    assert do(out["plan"], "f" * 32) == {"ok": True} and count(person) == 2


def test_proposal_times(person):
    def summary(start, end=None, sender="person"):
        out = planned(dict({"title": "T", "start": start}, **({"end": end} if end else {})), sender)
        assert out["ok"], out
        assert do(out["plan"], os.urandom(16).hex()) == {"ok": True}
        return out["summary"]
    assert summary("2026-10-20") == "Add on Tue 20 Oct 2026, all day: “T”"
    assert "DTSTART;VALUE=DATE:20261020\r\nDTEND;VALUE=DATE:20261021\r\n" in stored(person, "T")[1]
    assert summary("2026-10-20", "2026-10-22") == "Add on Tue 20 Oct 2026 to Thu 22 Oct 2026, all day: “T”"
    # someone in another zone, and across the change of the clocks here
    assert summary("2026-10-20T18:00-04:00") == "Add on Wed 21 Oct 2026, 00:00–01:00: “T”"
    assert summary("2026-10-27T09:00Z", "2026-10-27T09:30Z") == "Add on Tue 27 Oct 2026, 10:00–10:30: “T”"
    assert summary("2026-10-19T09:30+02:00", "2026-10-19T10:30+02:00").startswith("Add on Mon 19 Oct")  # going on


def test_proposal_means_the_same_moment_in_another_zone(person, monkeypatch):
    plan = planned(LUNCH)["plan"]
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    assert do(plan) == {"ok": True}
    assert "DTSTART:20261020T100000Z\r\n" in stored(person, "Lunch")[1]


def test_proposal_from_an_own_device_has_no_note(person):
    assert do(planned(LUNCH, "own-device")["plan"]) == {"ok": True}
    assert "X-GLASSINE-PROPOSED" not in stored(person, "Lunch")[1]


def test_proposal_changed_by_the_person_isnt_added_again(person):
    plan = planned(LUNCH)["plan"]
    assert do(plan)["ok"]
    path = CAL + "01234567-89ab-cdef-0123-456789abcdef.ics"
    text = stored(person, "Lunch")[1]
    assert person.put(path, text.replace("SUMMARY:Lunch", "SUMMARY:Late lunch"))[0] in (201, 204)
    assert do(plan) == {"ok": True} and count(person) == 1
    assert stored(person, "Late lunch")


def test_proposal_mark_with_something_else(person):
    assert do(planned(LUNCH)["plan"])["ok"]
    out = do(planned(dict(LUNCH, title="Dinner"))["plan"])
    assert out["ok"] is False and "something else" in out["error"] and "stale" not in out
    assert count(person) == 1 and not stored(person, "Dinner")


def test_proposal_keeps_its_calendar(person):
    assert person.store("MKCALENDAR", "/me/work/")[0] == 201
    person.call("Store", "SetDefault", "ss", "event", "/me/work/")
    out = planned(LUNCH)
    assert out["plan"]["calendar"] == "/me/work/" and " in “" in out["summary"]
    person.call("Store", "SetDefault", "ss", "event", CAL)
    assert do(out["plan"])["ok"] and stored(person, "Lunch")[0].endswith("work")
    gone = dict(out["plan"], calendar="/me/gone/")
    assert do(gone, "a" * 32)["stale"] is True
    assert count(person) == 1


@pytest.mark.parametrize("fields", [
    {}, {"title": "T"}, {"start": "2026-10-20"}, {"title": 1, "start": "2026-10-20"},
    {"title": " \n\u202e ", "start": "2026-10-20"}, {"title": "x" * 201, "start": "2026-10-20"},
    {"title": "\ud800", "start": "2026-10-20"}, {"title": "T", "start": "2026-10-20", "place": "P"},
    {"title": "T", "start": "tomorrow"}, {"title": "T", "start": "2026-10-20T12:00"},
    {"title": "T", "start": "2026-13-20"}, {"title": "T", "start": "2026-10-20T12:00+99:00"},
    {"title": "T", "start": "9999-12-31T23:59-12:00"}, {"title": "T", "start": "0001-01-01T00:00+12:00"},
    {"title": "T", "start": "2026-10-20", "end": "2026-10-20T12:00Z"},
    {"title": "T", "start": "2026-10-20", "end": None}, {"title": "T", "start": "2026-10-20", "end": "2026-10-19"},
    {"title": "T", "start": "2026-10-20T12:00Z", "end": "2026-10-20T12:00Z"},
    {"title": "T", "start": "2026-10-20", "end": "2026-11-20"},
    {"title": "T", "start": "2026-10-18"}, {"title": "T", "start": "2026-10-19T08:00+02:00"},
])
def test_proposal_refuses(person, fields):
    out = planned(fields)
    assert out["ok"] is False and out["error"].endswith(".") and "plan" not in out, out


def test_proposal_text_meant_to_do_harm(person):
    """It stays one title, and can't pass for the time or add lines to the event."""
    title = "Lunch” on Mon 1 Jan 2029, 09:00\r\nEND:VEVENT\r\nBEGIN:VALARM; $(reboot) \\n %s \u202eabc"
    out = planned(dict(LUNCH, title=title))
    assert out["ok"] and out["summary"].startswith("Add on Tue 20 Oct 2026, 12:00–13:00: “Lunch”")
    assert not re.search("[\r\n\u202e]", out["summary"])
    assert do(out["plan"])["ok"]
    text = stored(person, "Lunch")[1]
    assert text.count("\r\nEND:VEVENT") == 1 and "\r\nBEGIN:VALARM" not in text
    assert len(listed("tomorrow")) == 2


def test_proposal_plan_that_isnt_ours(person):
    plan = planned(LUNCH)["plan"]
    for change in ({"title": ""}, {"title": "a\nb"}, {"title": "\ud800"}, {"start": "soon"}, {"end": None},
                   {"calendar": "x"}, {"calendar": 1}, {"from": "me"}, {"more": 1}):
        assert do(dict(plan, **change)).get("stale") is True, change
    for mark in ("", "A" * 32, "0" * 31, "0" * 33, MARK + "\n", None):
        out = do(plan, mark)
        assert out["ok"] is False and "stale" not in out, mark
    assert planned(LUNCH, "me")["ok"] is False
    assert call(op="plan", tool="list_events", fields=LUNCH, **{"from": "person"})["ok"] is False
    assert count(person) == 0


def test_proposal_in_german(person, monkeypatch):
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.delenv("LC_MESSAGES", raising=False)
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert planned(LUNCH)["summary"] == "Eintragen: Di, 20. Okt. 2026, 12:00–13:00: „Lunch“"
    assert planned(dict(LUNCH, start="2026-10-01"))["error"] == "Dieser Termin ist schon vorbei."
    assert set(tools.PROPOSED["de"]) == set(tools.PROPOSED["en"])


def test_proposal_unknown_outcome_is_no_answer(person, monkeypatch):
    """Written, but the answer was lost: not a no, and the next call finds it."""
    plan = planned(LUNCH)["plan"]
    real = tools.Store.request

    def lost(self, method, *rest):
        out = real(self, method, *rest)
        if method == "PUT":
            raise ConnectionResetError
        return out
    monkeypatch.setattr(tools.Store, "request", lost)
    with pytest.raises(ConnectionResetError):
        do(plan)
    monkeypatch.setattr(tools.Store, "request", real)
    assert do(plan) == {"ok": True} and count(person) == 1


def test_proposal_with_the_program(person):
    day = (dt.date.today() + 3 * tools.DAY).isoformat()
    out = program(person, {"version": 1, "op": "plan", "tool": "add_event", "from": "person",
                           "fields": {"title": "Call", "start": day}})
    assert out["ok"], out
    req = {"version": 1, "op": "do", "tool": "add_event", "plan": out["plan"], "mark": MARK}
    assert program(person, req) == {"ok": True} == program(person, req)
    assert count(person) == 1
    out = program(person, dict(req, mark="b" * 32, plan=dict(out["plan"], calendar="/me/gone/")))
    assert out["ok"] is False and out["stale"] is True
    # without a store it isn't known whether an earlier call did it
    env = dict(person.env, DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "glassine-pim-tools")], env=env, text=True,
                       input=json.dumps(req), capture_output=True, timeout=15)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "")


def program(person, request, path=None):
    r = subprocess.run([sys.executable, path or os.path.join(ROOT, "bin", "glassine-pim-tools")], env=person.env,
                       input=request if isinstance(request, str) else json.dumps(request),
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0 and r.stderr == "", r.stderr
    assert len(r.stdout.encode()) < 65536
    return json.loads(r.stdout)


def test_the_program(person):
    req = {"version": 1, "op": "prepare", "tool": "add_event", "said": "",
           "arguments": {"title": "Call", "when": "tomorrow at 15:00"}}
    out = program(person, req)
    assert out["ok"], out
    out = program(person, dict(req, op="run", arguments=out["arguments"]))
    assert out["ok"] and out["result"].startswith("Added “Call” on "), out
    out = program(person, dict(req, op="run", tool="list_events", arguments={"when": "tomorrow"}))
    assert out["ok"] and out["result"].endswith("15:00–16:00: Call"), out
    for bad in ("", "nonsense", "[]", json.dumps(dict(req, version=2)), json.dumps(dict(req, tool="other")),
                json.dumps(dict(req, arguments={"title": 1}))):
        out = program(person, bad)
        assert out["ok"] is False and out["error"], (bad, out)


def test_the_program_without_a_store(person):
    env = dict(person.env, DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent")
    r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "glassine-pim-tools")], env=env, text=True,
                       input=json.dumps({"version": 1, "op": "run", "tool": "list_events",
                                         "arguments": {"when": "today"}, "said": ""}),
                       capture_output=True, timeout=15)
    assert r.returncode == 0 and r.stderr == ""
    assert json.loads(r.stdout) == {"ok": False, "error": "The calendar isn't available right now."}


def test_installed(person, tmpdir_short):
    dest = os.path.join(tmpdir_short, "dest")
    subprocess.run(["make", "-C", ROOT, "install", "DESTDIR=" + dest, "PREFIX=/opt/x"], check=True,
                   capture_output=True)
    with open(os.path.join(dest, "opt/x/share/glassine/tools/org.glassine.Calendar.json"), encoding="utf-8") as f:
        decl = json.load(f)
    assert decl["id"] == "org.glassine.Calendar" and decl["version"] == 1
    assert decl["command"] == ["/opt/x/libexec/glassine-pim/tools"]
    assert [(t["name"], t["changes"], t["parameters"]["required"]) for t in decl["tools"]] == [
        ("list_events", False, ["when"]), ("add_event", True, ["title", "when"])]
    for t in decl["tools"]:
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,47}", t["name"])
        assert all(p["type"] == "string" for p in t["parameters"]["properties"].values())
    offer = decl["tools"][1]["propose"]
    assert "propose" not in decl["tools"][0]
    assert (offer["kind"], offer["version"]) == ("org.glassine.Calendar.Event", 1)
    assert [(f["name"], f["type"], f.get("required", False)) for f in offer["fields"]] == [
        ("title", "text", True), ("start", "day-or-moment", True), ("end", "day-or-moment", False)]
    path = dest + decl["command"][0]
    assert os.access(path, os.X_OK)
    with open(path, encoding="utf-8") as f:
        script = f.read()
    # as installed, with DESTDIR put back for the test
    test = os.path.join(tmpdir_short, "tools")
    with open(test, "w", encoding="utf-8") as f:
        f.write(script.replace("/opt/x/lib", dest + "/opt/x/lib"))
    person.env.pop("PYTHONPATH")
    out = program(person, {"version": 1, "op": "run", "tool": "list_events", "arguments": {"when": "today"},
                           "said": ""}, test)
    assert out["ok"], out


def test_quick_with_thousands(person):
    """Well within the 15 s of a call (the device is several times slower than this machine).
    The items are written into the store's directory (one PUT each would take very long); the
    first read, which only fills the store's cache as each PUT would have, isn't timed."""
    person.access()
    request = {"version": 1, "op": "run", "tool": "list_events", "arguments": {"when": "tomorrow"}, "said": ""}
    assert program(person, request)["ok"]       # the store has made its collections
    folder = os.path.join(person.env["XDG_DATA_HOME"], "glassine-pim", "store", "collection-root", "me",
                          "calendar")
    start = dt.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0) - 1700 * tools.DAY
    for i in range(2000):
        at = start + i * tools.DAY
        with open(os.path.join(folder, "q%d.ics" % i), "w", newline="") as f:
            f.write(("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//GlassineOS//test//EN\r\nBEGIN:VEVENT\r\n"
                     "UID:q%d\r\nDTSTAMP:20260101T000000Z\r\nDTSTART:%s\r\nSUMMARY:Item %d\r\n%sEND:VEVENT\r\n"
                     "END:VCALENDAR\r\n") % (i, at.strftime("%Y%m%dT%H%M%S"), i,
                                               "RRULE:FREQ=YEARLY;COUNT=5\r\n" if i % 100 == 0 else ""))
    url, user, pw = person.access()
    t = time.monotonic()
    body = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            '<d:prop><d:getetag/></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            '<c:time-range start="20000101T000000Z" end="20000102T000000Z"/></c:comp-filter></c:comp-filter>'
            '</c:filter></c:calendar-query>')
    u = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=600)
    conn.request("REPORT", CAL, body, {"Content-Type": "application/xml", "Depth": "1", "Authorization":
                 "Basic " + base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()})
    assert conn.getresponse().status == 207
    conn.close()
    print("first read of 2000 new files: %.2f s" % (time.monotonic() - t))
    for when in ("tomorrow", "next appointment", "next week"):
        t = time.monotonic()
        out = program(person, dict(request, arguments={"when": when}))
        took = time.monotonic() - t
        print("%s: %.2f s" % (when, took))
        assert out["ok"] and "Item " in out["result"] and took < 5, (took, out)
