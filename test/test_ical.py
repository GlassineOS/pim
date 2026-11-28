# SPDX-License-Identifier: GPL-2.0-or-later
"""The line-level iCalendar/vCard helpers: they never rewrite a line they don't touch."""

from glassine_pim import ical

CAL = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\n"
       "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nEND:VTIMEZONE\r\n"
       "BEGIN:VTIMEZONE\r\nTZID:Unused\r\nEND:VTIMEZONE\r\n"
       "BEGIN:VEVENT\r\nUID:a\r\nDTSTAMP:20261101T000000Z\r\nDTSTART;TZID=Europe/Berlin:20261201T100000\r\n"
       "SUMMARY:A\r\nX-GLASSINE-INK:QUJD\r\nEND:VEVENT\r\n"
       "BEGIN:VEVENT\r\nUID:a\r\nRECURRENCE-ID:20261208T090000Z\r\nDTSTAMP:20261102T000000Z\r\n"
       "SUMMARY:A moved\r\nX-GLASSINE-INK:REVG\r\nEND:VEVENT\r\n"
       "BEGIN:VTODO\r\nUID:b\r\nLAST-MODIFIED:20261103T101010Z\r\nSUMMARY:B\r\nEND:VTODO\r\n"
       "END:VCALENDAR\r\n")


def test_split_keeps_lines_and_used_zones():
    items = ical.split_file(CAL)
    assert [(u, k) for u, k, _ in items] == [("a", "VEVENT"), ("b", "VTODO")]
    a = items[0][2]
    assert "TZID:Europe/Berlin" in a and "TZID:Unused" not in a
    assert a.count("BEGIN:VEVENT") == 2 and "X-GLASSINE-INK:REVG\r\n" in a
    assert ical.info(items[1][2])["modified"] == "20261103101010"


def test_info():
    i = ical.info(ical.split_file(CAL)[0][2])
    assert i["uid"] == "a" and i["kind"] == "VEVENT" and i["modified"] == "20261102000000"


def test_keep_x_props_only_when_all_dropped():
    a = ical.split_file(CAL)[0][2]
    stripped = a.replace("X-GLASSINE-INK:QUJD\r\n", "").replace("X-GLASSINE-INK:REVG\r\n", "")
    stripped = stripped.replace("SUMMARY:A\r\n", "SUMMARY:A, from the phone\r\n")
    kept = ical.keep_x_props(a, stripped)
    assert "SUMMARY:A, from the phone" in kept
    # each X- line back in its own occurrence
    first, second = kept.split("BEGIN:VEVENT")[1:]
    assert "X-GLASSINE-INK:QUJD" in first and "X-GLASSINE-INK:REVG" in second
    # an edit that keeps some app data is the app's own: left alone
    assert ical.keep_x_props(a, a.replace("X-GLASSINE-INK:REVG\r\n", "")) is None
    assert ical.keep_x_props(stripped, a) is None


def test_vcard_split():
    text = ("BEGIN:VCARD\nVERSION:4.0\nUID:c1\nFN:One\nEND:VCARD\n"
            "BEGIN:VCARD\nVERSION:4.0\nUID:c2\nFN:Two\nX-A:b\\,c,d\nEND:VCARD\n")
    items = ical.split_file(text)
    assert [u for u, _, _ in items] == ["c1", "c2"]
    assert items[1][2] == "BEGIN:VCARD\nVERSION:4.0\nUID:c2\nFN:Two\nX-A:b\\,c,d\nEND:VCARD\n"
