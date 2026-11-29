# SPDX-License-Identifier: GPL-2.0-or-later
"""Hrefs: pim keeps them decoded and sends them percent-encoded once (a server path with a
space, an umlaut or a literal %)."""

import os
import re

from glassine_pim import dav
from glassine_pim.discovery import parse_address
from glassine_pim.sync import engine

ODD = [("/remote.php/dav/addressbooks/users/alice/Gemeinsame Kontakte/",
        "/remote.php/dav/addressbooks/users/alice/Gemeinsame%20Kontakte/"),
       ("/dav/calendars/alice/Familie Müller/", "/dav/calendars/alice/Familie%20M%C3%BCller/"),
       ("/dav/calendars/alice/100% Team/", "/dav/calendars/alice/100%25%20Team/"),
       ("/dav/calendars/alice/50%25/", "/dav/calendars/alice/50%2525/")]


def test_wire_encodes_once_and_unwire_undoes_it():
    for decoded, onwire in ODD:
        assert dav.wire(decoded) == onwire
        assert dav.unwire(onwire) == decoded


def test_wire_leaves_plain_hrefs_as_they_are():
    # what worked before the fix goes out byte for byte (pimsync keys its state on it)
    for h in ("/me/work-ab12cd/", "/remote.php/dav/calendars/alice@example.org/personal/",
              "/dav/~alice/a-b_c.d/x;y=1,z+(2)!$&'*:/"):
        assert dav.wire(h) == h


def test_multistatus_and_href_of_decode():
    body = ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            '<d:response><d:href>/u/Gemeinsame%20Kontakte/</d:href><d:propstat><d:prop><d:displayname>x'
            '</d:displayname><c:calendar-home-set><d:href>/u/100%25%20M%C3%BCller/</d:href></c:calendar-home-set>'
            '</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>')
    ms = dav.multistatus(body)
    assert list(ms) == ["/u/Gemeinsame Kontakte/"]
    home = ms["/u/Gemeinsame Kontakte/"]["{urn:ietf:params:xml:ns:caldav}calendar-home-set"]
    assert dav.href_of(home) == "/u/100% Müller/"


class FakeConn:
    def __init__(self, answers):
        self.answers, self.paths = answers, []

    def request(self, method, path, body=None, headers=None, auth=True):
        path.encode("ascii")      # http.client refuses anything else
        assert " " not in path
        self.paths.append(path)
        return 207, {}, self.answers[path].encode()


def _ms(*hrefs):
    return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">%s</d:multistatus>'
            % "".join('<d:response><d:href>%s</d:href><d:propstat><d:prop><d:getetag>"1"</d:getetag></d:prop>'
                      '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>' % h for h in hrefs))


def test_propfind_and_counts_of_odd_hrefs():
    answers = {}
    for decoded, onwire in ODD:
        answers[onwire] = _ms(onwire, onwire + "a.vcf", onwire + "b%20c.vcf")
    conn = FakeConn(answers)
    run = engine.Run.__new__(engine.Run)
    for decoded, onwire in ODD:
        assert run._count(conn, decoded) == 2
    assert conn.paths == [w for _, w in ODD]


def test_pimsync_config_gets_encoded_hrefs(tmp_path):
    job = {"account": {"base": "https://cloud.example.org", "user": "alice", "pin": None,
                       "caldav_home": "/dav/calendars/alice/", "carddav_home": "/dav/addressbooks/Alice Smith/",
                       "principal": "/dav/principals/alice/", "links": []},
           "secret": "s3cret", "store": {"port": 1, "password": "p"}, "status_dir": str(tmp_path / "status"),
           "versions_dir": str(tmp_path / "versions"), "run_dir": str(tmp_path / "run")}
    run = engine.Run(job)
    links = [{"local": "/me/c%d/" % i, "remote": d, "type": "addressbook" if i == 0 else "calendar",
              "read_only": False} for i, (d, _) in enumerate(ODD)]
    with open(run._config(links, {})) as f:
        conf = f.read()
    hrefs_b = re.findall(r'href_b "([^"]*)"', conf)
    assert hrefs_b == [w for _, w in ODD]
    assert re.findall(r'--remote-collection\\?" \\?"([^"\\]*)', conf) == [w for _, w in ODD]
    assert "url https://cloud.example.org/dav/addressbooks/Alice%20Smith/\n" in conf
    assert " " not in "".join(re.findall(r"url (\S+)", conf))
    assert all(x.isascii() for x in conf)
    os.unlink(run.conf_path)


def test_typed_address_path_is_kept_decoded():
    assert parse_address("https://cloud.example.org/dav/Gemeinsame%20Kontakte/", "other")[1] == \
        "/dav/Gemeinsame Kontakte/"


def test_refused_entries_are_kept_by_decoded_href(tmp_path):
    job = {"account": {"base": "https://cloud.example.org", "user": "alice", "links": []}, "secret": "s",
           "store": {"port": 1, "password": "p"}, "run_dir": str(tmp_path)}
    run = engine.Run(job)
    item = "/dav/calendars/alice/100%25%20Team/big.ics"
    req = b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:big\r\nSUMMARY:Big\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    run.observe_remote("PUT", item, 413, {}, req, b"")
    assert list(run.refused) == ["/dav/calendars/alice/100% Team/big.ics"]
    assert run.refused["/dav/calendars/alice/100% Team/big.ics"]["href"].startswith("/dav/calendars/alice/100% Team/")
    run.observe_remote("PUT", item, 201, {"etag": '"2"'}, req, b"")
    assert run.refused == {}
