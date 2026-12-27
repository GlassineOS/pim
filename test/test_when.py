# SPDX-License-Identifier: GPL-2.0-or-later
"""The days and times people say (assistant tools), German and English, against a fixed moment.
Pure: no store, no bus."""

import datetime as dt

import pytest

from glassine_pim.when import Unclear, parse

NOW = dt.datetime(2026, 12, 27, 10, 0)      # a Sunday


def told(text, **kw):
    """(first, last, start, end) as short text; "-" for what wasn't said."""
    w = parse(text, NOW, **kw)
    if w is None:
        return None
    f = lambda v, fmt: v.strftime(fmt) if v else "-"   # noqa: E731
    return " ".join([f(w.first, "%m-%d"), f(w.last, "%m-%d"), f(w.start, "%H:%M"), f(w.end, "%H:%M")])


TOMORROW = "12-28 12-28 "
TIMES = [
    # clock idioms; "halb zehn" is half an hour before ten
    ("halb zehn", "09:30"), ("um halb zehn", "09:30"), ("half past nine", "09:30"), ("half nine", "09:30"),
    ("um halb eins", "12:30"), ("viertel nach 8", "08:15"), ("Viertel nach acht", "08:15"),
    ("Viertel vor neun", "08:45"), ("viertel vor 9", "08:45"), ("dreiviertel neun", "08:45"),
    ("viertel neun", "08:15"), ("quarter past four", "16:15"), ("quarter to nine", "08:45"),
    ("quarter to one", "12:45"), ("ten to eleven", "10:50"), ("five past nine", "09:05"),
    ("fünf vor halb zehn", "09:25"), ("fuenf nach halb neun", "08:35"), ("zehn vor 9", "08:50"),
    ("15 Uhr", "15:00"), ("um 15 Uhr 30", "15:30"), ("15:30", "15:30"), ("um 15.30", "15:30"),
    ("15.30 Uhr", "15:30"), ("3 pm", "15:00"), ("3pm", "15:00"), ("3 p.m.", "15:00"), ("3:30 pm", "15:30"),
    ("9 am", "09:00"), ("12 am", "00:00"), ("12 pm", "12:00"), ("at 0900", "09:00"), ("9 o'clock", "09:00"),
    ("acht Uhr abends", "20:00"), ("um 8 Uhr früh", "08:00"), ("mittags", "12:00"), ("12 Uhr mittags", "12:00"),
    ("mittags um 1", "13:00"), ("noon", "12:00"), ("nachts um 2", "02:00"), ("at nine thirty", "09:30"),
    # a bare hour: the reading between 08:00 and 20:00
    ("um 3", "15:00"), ("at 1", "13:00"), ("um 7 Uhr", "19:00"), ("um 9", "09:00"), ("um 12", "12:00"),
    ("03:30", "03:30"), ("um 3:30", "15:30"), ("um eins", "13:00"), ("halb acht", "19:30"),
]


@pytest.mark.parametrize("text,time", TIMES)
def test_clock_times(text, time):
    assert told("morgen " + text) == TOMORROW + time + " -"


DAYS = [
    ("heute", "12-27 12-27"), ("today", "12-27 12-27"), ("morgen", "12-28 12-28"),
    ("tomorrow", "12-28 12-28"), ("übermorgen", "12-29 12-29"), ("uebermorgen", "12-29 12-29"),
    ("the day after tomorrow", "12-29 12-29"), ("gestern", "12-26 12-26"),
    ("Montag", "12-28 12-28"), ("am Dienstag", "12-29 12-29"), ("nächsten Dienstag", "12-29 12-29"),
    ("next Tuesday", "12-29 12-29"), ("on Friday", "01-01 01-01"), ("am kommenden Freitag", "01-01 01-01"),
    ("letzten Montag", "12-21 12-21"), ("Sonntag", "12-27 12-27"), ("next Sunday", "01-03 01-03"),
    ("am 3. Januar", "01-03 01-03"), ("3.1.", "01-03 01-03"), ("am 3.1", "01-03 01-03"),
    ("05.01.2027", "01-05 01-05"), ("2027-01-05", "01-05 01-05"), ("3 January", "01-03 01-03"),
    ("January 3rd", "01-03 01-03"), ("am 3.", "01-03 01-03"), ("on the 5th", "01-05 01-05"),
    ("Montag, den 28. Dezember", "12-28 12-28"),
    ("in 3 Tagen", "12-30 12-30"), ("in 3 days", "12-30 12-30"), ("in a week", "01-03 01-03"),
    ("in zwei Wochen", "01-10 01-10"), ("heute in einer Woche", "01-03 01-03"),
    ("diese Woche", "12-27 12-27"), ("nächste Woche", "12-28 01-03"), ("next week", "12-28 01-03"),
    ("übernächste Woche", "01-04 01-10"), ("letzte Woche", "12-14 12-20"),
    ("am Wochenende", "12-27 12-27"), ("next weekend", "01-02 01-03"),
    ("nächste Woche Dienstag", "12-29 12-29"), ("Tuesday next week", "12-29 12-29"),
    ("Montag bis Mittwoch", "12-28 12-30"), ("from Monday to Wednesday", "12-28 12-30"),
    ("vom 3. bis 5. Januar", "01-03 01-05"), ("3-5 January", "01-03 01-05"),
    ("January 3 to 5", "01-03 01-05"), ("heute und morgen", "12-27 12-28"),
    ("next month", "01-01 01-31"), ("im Januar", "01-01 01-31"), ("3 Tage lang ab Montag", "12-28 12-30"),
    # a part of a day is not a second "tomorrow"
    ("morgen früh", "12-28 12-28"), ("Dienstagmorgen", "12-29 12-29"), ("Dienstag morgen", "12-29 12-29"),
    ("heute morgen", "12-27 12-27"), ("tomorrow morning", "12-28 12-28"), ("this afternoon", "12-27 12-27"),
    ("heute Abend", "12-27 12-27"),
]


@pytest.mark.parametrize("text,days", DAYS)
def test_days(text, days):
    assert told(text) == days + " - -"


BOTH = [
    ("Trag morgen um halb zehn den Zahnarzt ein", TOMORROW + "09:30 -"),
    ("tomorrow at half past nine", TOMORROW + "09:30 -"),
    ("Viertel vor neun morgen", TOMORROW + "08:45 -"),
    ("Mittwoch abend um 7", "12-30 12-30 19:00 -"),
    ("tonight at 8", "12-27 12-27 20:00 -"),
    ("at noon on Friday", "01-01 01-01 12:00 -"),
    ("um 9 am Montag", TOMORROW + "09:00 -"),
    ("Friday 9 am", "01-01 01-01 09:00 -"),
    ("Termin am 05.01.2027 um 8 Uhr 15", "01-05 01-05 08:15 -"),
    ("morgen Raum 3 um 14 Uhr", TOMORROW + "14:00 -"),
    ("morgen um 18 Uhr Essen mit 4 Personen", TOMORROW + "18:00 -"),
    ("bitte um ein Treffen am Montag", TOMORROW + "- -"),
    # a weekday that is today: today while the time is still ahead
    ("Sonntag um 11", "12-27 12-27 11:00 -"),
    ("Sonntag um 9", "01-03 01-03 09:00 -"),
    # ranges
    ("morgen von 14 bis 16 Uhr", TOMORROW + "14:00 16:00"),
    ("tomorrow from 2 to 4 pm", TOMORROW + "14:00 16:00"),
    ("tomorrow 2-4pm", TOMORROW + "14:00 16:00"),
    ("morgen 14-16 Uhr", TOMORROW + "14:00 16:00"),
    ("morgen zwischen 2 und 4", TOMORROW + "14:00 16:00"),
    ("morgen um 9 Uhr bis 11", TOMORROW + "09:00 11:00"),
    ("tomorrow from 11 to 1 pm", TOMORROW + "11:00 13:00"),
    ("tomorrow from 9 to 5", TOMORROW + "09:00 17:00"),
    ("morgen 14 bis 15:30", TOMORROW + "14:00 15:30"),
    ("morgen von halb zehn bis elf", TOMORROW + "09:30 11:00"),
    ("morgen 22 bis 1 Uhr", TOMORROW + "22:00 01:00"),
]


@pytest.mark.parametrize("text,expected", BOTH)
def test_days_with_times(text, expected):
    assert told(text) == expected


def test_relative_times():
    assert told("in zwei Stunden") == "12-27 12-27 12:00 -"
    assert told("in a half hour") == "12-27 12-27 10:30 -"
    assert told("in 30 Minuten") == "12-27 12-27 10:30 -"
    # "heute um 8" after eight in the morning is tonight; alone it is, too
    assert told("heute um 8") == "12-27 12-27 20:00 -"
    assert told("um 8") == "- - 20:00 -"


@pytest.mark.parametrize("text,minutes", [
    ("morgen um 9 für zwei Stunden", 120), ("morgen um 9, 30 Minuten", 30),
    ("morgen um 9 für eine halbe Stunde", 30), ("morgen 10 Uhr, anderthalb Stunden", 90),
    ("tomorrow 10am for an hour and a half", 90), ("1,5 Stunden morgen 10 Uhr", 90),
    ("tomorrow at 10 for 90 minutes", 90), ("morgen um 10 Uhr 2 Stunden lang", 120),
])
def test_durations(text, minutes):
    w = parse(text, NOW)
    assert w.duration == dt.timedelta(minutes=minutes) and w.start is not None


@pytest.mark.parametrize("text", [
    "nächster Termin", "next appointment", "what's my next dentist appointment",
    "wann ist mein nächster Zahnarzttermin", "what's next",
])
def test_the_next_one(text):
    w = parse(text, NOW, looking=True)
    assert w.next_only and w.first is None


def test_next_weekday_is_not_the_next_appointment():
    assert not parse("next Monday meeting", NOW).next_only
    assert not parse("nächste Woche Termin", NOW).next_only


def test_repeating():
    assert parse("jeden Montag um 9", NOW).repeating
    assert parse("every Friday", NOW).repeating
    assert parse("daily at 8", NOW).repeating


@pytest.mark.parametrize("text", [
    "", "soon", "irgendwann", "Mittagessen mit Alex", "May I see my calendar", "the report", "Raum 3",
])
def test_no_time_in_it(text):
    assert parse(text, NOW) is None


@pytest.mark.parametrize("text", [
    "heute oder morgen", "am Montag um 9 oder um 10", "um 25 Uhr", "um 25:00", "31.2.",
    "Dienstag, 28. Dezember", "bis 16 Uhr", "von 16 bis 14 Uhr morgen am 1.1.2027 und 2.3.2027",
    "vom 5. bis 3. Januar",
])
def test_unclear(text):
    with pytest.raises(Unclear) as e:
        parse(text, NOW)
    assert str(e.value).endswith(".") and "\n" not in str(e.value)


def test_past_dates_only_when_looking():
    # a date without a year is the next one; asked about, one just passed is this year's
    assert parse("am 20. Dezember", NOW).first == dt.date(2027, 12, 20)
    assert parse("am 20. Dezember", NOW, looking=True).first == dt.date(2026, 12, 20)


def test_any_text_is_taken():
    """Whatever is typed: an answer or Unclear, never another error."""
    import random
    words = ("um am at 3 9:30 . - bis to halb viertel uhr pm montag next nächste woche week in tage "
             "0 99 2027 january januar 31 für stunden von from <D1> <C9> morgen , ! and und").split()
    rnd = random.Random(1)
    for _ in range(3000):
        text = " ".join(rnd.choice(words) for _ in range(rnd.randint(1, 9)))
        for looking in (False, True):
            try:
                parse(text, NOW, looking)
            except Unclear:
                pass
    assert parse("x" * 100000, NOW) is None
