# SPDX-License-Identifier: GPL-2.0-or-later
"""The account service and sync against test calendar servers on 127.0.0.1 (pim spec 001
FR-020-FR-060)."""

import os
import shutil
import tempfile
import threading
import time

import pytest

from gi.repository import Gio, GLib

from conftest import Person
from servers import Certs, Front, Radicale, free_port

EVENT = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//test//EN\r\nBEGIN:VEVENT\r\nUID:{uid}\r\n"
         "DTSTAMP:{stamp}\r\nLAST-MODIFIED:{stamp}\r\nDTSTART:20261201T100000Z\r\nDTEND:20261201T110000Z\r\n"
         "SUMMARY:{summary}\r\n{extra}END:VEVENT\r\nEND:VCALENDAR\r\n")
CARD = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nN:{name};;;;\r\n{extra}END:VCARD\r\n"
PW = "correct-horse-battery"


def event(uid, summary, stamp="20261101T000000Z", extra=""):
    return EVENT.format(uid=uid, summary=summary, stamp=stamp, extra=extra)


@pytest.fixture(scope="module")
def certs():
    d = tempfile.mkdtemp(prefix="pim-certs-")
    yield Certs(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def backend():
    d = tempfile.mkdtemp(prefix="pim-remote-")
    r = Radicale(d, {"alice": PW})
    r.mkcalendar("alice", "work", "Work")
    r.mkaddressbook("alice", "people", "People")
    yield r
    r.stop()
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def made():
    out = []
    yield out
    for x in out:
        x.stop()


ENV = {"GLASSINE_PIM_LOCAL_DEBOUNCE": "1", "GLASSINE_PIM_LOCAL_MAX": "2", "GLASSINE_PIM_PERIOD": "600",
       "GLASSINE_PIM_RETRY": "600", "GLASSINE_PIM_STATUS_EVERY": "1", "GLASSINE_PIM_LOGIN_POLL": "1",
       "GLASSINE_PIM_WAKE_CHECK": "600"}


@pytest.fixture
def pim(certs, make_person):
    def make(**extra):
        env = dict(ENV, SSL_CERT_FILE=certs.ca)
        env.update(extra)
        return make_person(env)
    return make


def state(p, flow):
    return p.call("Flow", "GetState", path=flow)


def wait_state(p, flow, want, timeout=30):
    want = (want,) if isinstance(want, str) else want
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = state(p, flow)
        if s["state"] in want:
            return s
        time.sleep(0.1)
    raise AssertionError("flow stayed at %r, wanted %r (log: %s)" % (s, want, p.read_log()[-3000:]))


def wait_status(p, aid, cond, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = p.call("Accounts", "GetAccount", "s", aid)["status"]
        if cond(st):
            return st
        time.sleep(0.2)
    raise AssertionError("status stayed %r (log: %s; sync: %s)" % (st, p.read_log()[-3000:], sync_log(p)))


def sync_log(p):
    try:
        with open(os.path.join(p.home, "state", "glassine-pim", "sync.log"), errors="replace") as f:
            return f.read()[-4000:]
    except OSError:
        return ""


def synced_after(t):
    return lambda st: st["state"] == "synced" and st["last_sync"] >= t


def add_other(p, front, user="alice", password=PW, address=None):
    """The whole flow for an other server; returns (account id, the choose state)."""
    flow = p.call("Accounts", "StartFlow", "s", "other")
    assert state(p, flow)["state"] == "address"
    p.call("Flow", "SubmitAddress", "s", address or "localhost:%d" % front.port, path=flow)
    s = wait_state(p, flow, "password")
    assert "app password" in s["words"]
    p.call("Flow", "SubmitPassword", "ss", user, password, path=flow)
    choose = wait_state(p, flow, "choose")
    p.call("Flow", "Choose", "asa{ss}", [c["remote"] for c in choose["collections"]], choose["defaults"], path=flow)
    wait_state(p, flow, "leaves")
    p.call("Flow", "Confirm", "b", False, path=flow)
    done = wait_state(p, flow, "done")
    return done["account"], choose


def test_add_other_server_and_sync_both_ways(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    backend.put("alice", "/alice/work/remote-1.ics", event("remote-1", "Standup",
                                                           extra="X-GLASSINE-INK:QUJD\r\n"))
    p = pim()
    t0 = time.time()
    aid, choose = add_other(p, front)
    by = {c["name"]: c for c in choose["collections"]}
    assert by["Work"]["type"] == "calendar" and set(by["Work"]["kinds"]) == {"event", "todo"}
    assert by["People"]["kinds"] == ["contact"] and not by["Work"]["read_only"]
    acc = p.call("Accounts", "ListAccounts")
    assert [a["id"] for a in acc] == [aid] and acc[0]["name"] == "alice@localhost"
    wait_status(p, aid, synced_after(t0))
    work = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Work")
    # the server's item is here, X- line and all
    st, _, body = p.get(work["href"] + "remote-1.ics")
    assert st == 200 and "X-GLASSINE-INK:QUJD" in body.decode()
    # new events go to the account's calendar
    assert p.call("Store", "GetDefaults")["event"] == work["href"]
    # a change made here goes out within the local debounce
    t1 = time.time()
    assert p.put(work["href"] + "local-1.ics", event("local-1", "Lunch", extra="X-GLASSINE-SHOW:neaten\r\n"))[0] == 201
    wait_status(p, aid, lambda st: synced_after(t1)(st) and st["waiting"] == 0)
    items = backend.items("alice", "/alice/work/")
    assert any("UID:local-1" in t and "X-GLASSINE-SHOW:neaten" in t for t in items.values()), items
    # the server's change comes in on Sync now
    backend.put("alice", "/alice/work/remote-2.ics", event("remote-2", "Review"))
    t2 = time.time()
    p.call("Accounts", "SyncNow", "s", aid)
    wait_status(p, aid, synced_after(t2))
    assert p.get(work["href"] + "remote-2.ics")[0] == 200


def test_wrong_password_and_http_refused(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "other")
    p.call("Flow", "SubmitAddress", "s", "http://localhost:%d" % front.port, path=flow)
    s = state(p, flow)
    assert s["state"] == "address" and "https" in s["words"]
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", "wrong", path=flow)
    s = wait_state(p, flow, "password", 30)
    end = time.monotonic() + 30
    while "refused" not in s["words"] and time.monotonic() < end:
        time.sleep(0.1)
        s = state(p, flow)
    assert "refused the sign-in" in s["words"] and "user name and the password" in s["words"]
    # Back keeps what was typed
    p.call("Flow", "Back", path=flow)
    s = state(p, flow)
    assert s["state"] == "address" and s["address"] == "localhost:%d" % front.port
    p.call("Flow", "Cancel", path=flow)
    assert state(p, flow)["state"] == "cancelled"
    assert p.call("Accounts", "ListAccounts") == []


def test_cancel_leaves_nothing_behind(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    before = p.call("Store", "ListCollections")
    secrets_before = _secret_items()
    flow = p.call("Accounts", "StartFlow", "s", "other")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    c = wait_state(p, flow, "choose")
    p.call("Flow", "Choose", "asa{ss}", [x["remote"] for x in c["collections"]], c["defaults"], path=flow)
    wait_state(p, flow, "leaves")
    p.call("Flow", "Cancel", path=flow)
    assert p.call("Accounts", "ListAccounts") == []
    assert p.call("Store", "ListCollections") == before
    assert _secret_items() == secrets_before


def test_same_account_twice_is_refused(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    flow = p.call("Accounts", "StartFlow", "s", "other")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    s = wait_state(p, flow, "exists")
    assert s["account"] == aid
    assert len(p.call("Accounts", "ListAccounts")) == 1


def test_untrusted_certificate_then_changed(pim, backend, certs, made):
    front = Front(backend, certs, cert="self1")
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "other")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    s = wait_state(p, flow, "certificate")
    assert s["fingerprint"] == certs.fingerprint("self1") and s["host"] == "localhost"
    p.call("Flow", "TrustCertificate", path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    c = wait_state(p, flow, "choose")
    p.call("Flow", "Choose", "asa{ss}", [x["remote"] for x in c["collections"]], c["defaults"], path=flow)
    wait_state(p, flow, "leaves")
    p.call("Flow", "Confirm", "b", False, path=flow)
    aid = wait_state(p, flow, "done")["account"]
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    # another certificate on the same server: syncing stops with the words of FR-032
    front.restart("self2")
    p.call("Accounts", "SyncNow", "s", aid)
    st = wait_status(p, aid, lambda st: st["state"] == "certificate")
    assert st["words"] == "The server's certificate changed" and st["action"] == "trust"
    # trusting the new one through Reconnect brings it back
    flow = p.call("Accounts", "Reconnect", "s", aid)
    s = wait_state(p, flow, "certificate")
    assert s["fingerprint"] == certs.fingerprint("self2")
    p.call("Flow", "TrustCertificate", path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    wait_state(p, flow, "done")
    t = time.time()
    wait_status(p, aid, synced_after(t - 1))


def test_discovery_names_another_host(pim, backend, certs, made):
    target = Front(backend, certs)
    made.append(target)
    front = Front(backend, certs, redirect="https://127.0.0.1:%d/" % target.port)
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "other")
    # the domain only: the address itself has no service at /sub/, discovery finds it elsewhere
    p.call("Flow", "SubmitAddress", "s", "https://localhost:%d/nothing/" % front.port, path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    s = wait_state(p, flow, ("confirm-host", "choose"))
    assert s["state"] == "confirm-host" and s["host"] == "127.0.0.1"
    p.call("Flow", "AcceptHost", path=flow)
    s = wait_state(p, flow, "choose")
    assert {c["name"] for c in s["collections"]} == {"Work", "People"}


@pytest.mark.skipif(not os.environ.get("GLASSINE_PIM_TEST_DNS"), reason="needs test/container.sh's DNS")
def test_discovery_by_dns_srv(pim, backend, certs, made):
    """name@example.org: example.org itself has no address; its SRV record names localhost."""
    front = Front(backend, certs, port=45443)
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "other")
    p.call("Flow", "SubmitAddress", "s", "alice@example.org", path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    s = wait_state(p, flow, ("confirm-host", "choose"))
    assert s["state"] == "confirm-host" and s["host"] == "localhost"
    p.call("Flow", "AcceptHost", path=flow)
    s = wait_state(p, flow, "choose")
    assert {c["name"] for c in s["collections"]} == {"Work", "People"}


def test_captive_portal_is_not_a_server(pim, backend, certs, made):
    front = Front(backend, certs, mode="portal")
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "other")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "password")
    p.call("Flow", "SubmitPassword", "ss", "alice", PW, path=flow)
    s = wait_state(p, flow, "address")
    assert "No calendar or contacts service was found" in s["words"]


def test_nextcloud_sign_in_in_the_browser(pim, backend, certs, made):
    front = Front(backend, certs, mode="nextcloud")
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "nextcloud")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    s = wait_state(p, flow, "browser")
    assert s["login_url"].startswith(front.base + "/login/v2/flow/")
    front.grant("alice")
    c = wait_state(p, flow, "choose")
    assert {x["name"] for x in c["collections"]} == {"Work", "People"}
    p.call("Flow", "Choose", "asa{ss}", [x["remote"] for x in c["collections"]], c["defaults"], path=flow)
    wait_state(p, flow, "leaves")
    p.call("Flow", "Confirm", "b", False, path=flow)
    aid = wait_state(p, flow, "done")["account"]
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    assert not front.revoked
    # the main password was never typed: the secret kept is the app password
    assert _secret_items(aid) == [next(iter(front.app_passwords))]


def test_nextcloud_cancel_after_grant_gives_the_app_password_back(pim, backend, certs, made):
    front = Front(backend, certs, mode="nextcloud")
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "nextcloud")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "browser")
    front.grant("alice")
    wait_state(p, flow, "choose")
    p.call("Flow", "Cancel", path=flow)
    end = time.monotonic() + 10
    while not front.revoked and time.monotonic() < end:
        time.sleep(0.1)
    assert front.revoked and not front.app_passwords


def test_nextcloud_wait_times_out(pim, backend, certs, made):
    front = Front(backend, certs, mode="nextcloud")
    made.append(front)
    p = pim(GLASSINE_PIM_LOGIN_WAIT="3")
    flow = p.call("Accounts", "StartFlow", "s", "nextcloud")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "browser")
    s = wait_state(p, flow, "timed-out", 20)
    assert "20 minutes" in s["words"]


def test_password_revoked_during_a_sync_ends_it(pim, backend, certs, made):
    """pimsync repeats a refused PROPFIND without end: the run stops at the refusal instead."""
    front = Front(backend, certs)
    made.append(front)
    backend.put("alice", "/alice/work/c.ics", event("c", "First"))
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    p.call("Accounts", "SetPaused", "sb", aid, True)
    backend.put("alice", "/alice/work/c.ics", event("c", "Changed", "20261102T000000Z"))
    real, refused = front.handle, []

    def handle(method, path, headers, body):
        r = real(method, path, headers, body)
        if method == "REPORT":          # the run is past its own look at the server: pimsync is reading
            backend.set_password("alice", "new-password")
        if r[0] == 401:
            refused.append(path)
        return r
    front.handle = handle
    p.call("Accounts", "SetPaused", "sb", aid, False)
    wait_status(p, aid, lambda st: st["state"] == "sign-in", 20)
    n = len(refused)
    assert 1 <= n < 8, refused
    time.sleep(3)
    assert len(refused) == n, "still asking after the run ended"


def test_conflict_later_wins_and_the_other_is_kept(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    backend.put("alice", "/alice/work/c.ics", event("c", "First", "20261101T000000Z"))
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    work = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Work")
    p.call("Accounts", "SetPaused", "sb", aid, True)
    assert p.call("Accounts", "GetAccount", "s", aid)["status"]["state"] == "paused"
    backend.put("alice", "/alice/work/c.ics", event("c", "On the server", "20261102T000000Z"))
    time.sleep(1.1)
    assert p.put(work["href"] + "c.ics", event("c", "On the device", "20261103T000000Z"))[0] in (201, 204)
    t = time.time()
    p.call("Accounts", "SetPaused", "sb", aid, False)    # resuming syncs at once
    wait_status(p, aid, synced_after(t))
    assert "SUMMARY:On the device" in backend.get("alice", "/alice/work/c.ics")[2].decode()
    assert "SUMMARY:On the device" in p.get(work["href"] + "c.ics")[2].decode()
    kept = p.call("Accounts", "ListReplaced", "s", aid)
    assert len(kept) == 1 and kept[0]["side"] == "server" and "On the server" in kept[0]["text"]
    # bringing it back makes it the item again, everywhere
    p.call("Accounts", "RestoreReplaced", "ss", aid, kept[0]["id"])
    wait_status(p, aid, lambda st: st["waiting"] == 0 and st["state"] == "synced", 30)
    end = time.monotonic() + 20
    while "On the server" not in backend.get("alice", "/alice/work/c.ics")[2].decode() and time.monotonic() < end:
        time.sleep(0.2)
    assert "SUMMARY:On the server" in backend.get("alice", "/alice/work/c.ics")[2].decode()


def _work(p, aid):
    return next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Work")


def _linked(p, front, backend, *items):
    for uid, summary in items:
        backend.put("alice", "/alice/work/%s.ics" % uid, event(uid, summary))
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    return aid, _work(p, aid)


def _sync(p, aid):
    t = time.time()
    p.call("Accounts", "SyncNow", "s", aid)
    return wait_status(p, aid, synced_after(t))


def test_conflict_server_wins_when_it_changed_later(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend, ("c", "First"))
    p.call("Accounts", "SetPaused", "sb", aid, True)
    # the device's own LAST-MODIFIED says later, but the server recorded its change later:
    # the times each side recorded decide first
    p.put(work["href"] + "c.ics", event("c", "On the device", "20301231T000000Z"))
    time.sleep(1.1)
    backend.put("alice", "/alice/work/c.ics", event("c", "On the server", "20261102T000000Z"))
    t = time.time()
    p.call("Accounts", "SetPaused", "sb", aid, False)
    wait_status(p, aid, synced_after(t))
    assert "SUMMARY:On the server" in p.get(work["href"] + "c.ics")[2].decode()
    assert "SUMMARY:On the server" in backend.get("alice", "/alice/work/c.ics")[2].decode()
    kept = p.call("Accounts", "ListReplaced", "s", aid)
    assert len(kept) == 1 and kept[0]["side"] == "device" and "On the device" in kept[0]["text"]


def test_restore_during_a_running_sync_waits_for_it_and_survives(pim, backend, certs, made):
    """Issue #8: a restore made while a sync is running is written after that sync, so the
    running sync cannot put the version it read back over the restored one."""
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend, ("c", "First"))
    p.call("Accounts", "SetPaused", "sb", aid, True)
    backend.put("alice", "/alice/work/c.ics", event("c", "On the server", "20261102T000000Z"))
    time.sleep(1.1)
    assert p.put(work["href"] + "c.ics", event("c", "On the device", "20261103T000000Z"))[0] in (201, 204)
    t = time.time()
    p.call("Accounts", "SetPaused", "sb", aid, False)
    wait_status(p, aid, synced_after(t))
    kept = p.call("Accounts", "ListReplaced", "s", aid)
    assert len(kept) == 1 and kept[0]["side"] == "server" and "On the server" in kept[0]["text"]
    # a sync that stays running: the front holds every request until the gate opens
    gate = threading.Event()
    front.hold = gate
    errors = []
    th = None
    try:
        p.call("Accounts", "SyncNow", "s", aid)
        end = time.monotonic() + 20
        while not front.held and time.monotonic() < end:
            time.sleep(0.05)
        assert front.held, p.read_log()[-2000:]
        assert p.call("Accounts", "GetAccount", "s", aid)["status"]["state"] == "syncing"

        def restore():
            try:
                p.call("Accounts", "RestoreReplaced", "ss", aid, kept[0]["id"])
            except Exception as e:  # noqa: BLE001 -- asserted below
                errors.append(e)

        th = threading.Thread(target=restore, daemon=True)
        th.start()
        time.sleep(1)   # an unqueued restore would have written by now
        assert th.is_alive()
        assert "SUMMARY:On the device" in p.get(work["href"] + "c.ics")[2].decode()
        assert len(p.call("Accounts", "ListReplaced", "s", aid)) == 1
    finally:
        gate.set()
        front.hold = None
    th.join(30)
    assert not th.is_alive() and not errors, errors
    # and the restored version is the item again, here and on the server, with no new
    # "changed in two places" version kept from the sync it waited behind
    assert "SUMMARY:On the server" in p.get(work["href"] + "c.ics")[2].decode()
    wait_status(p, aid, lambda st: st["waiting"] == 0 and st["state"] == "synced", 30)
    end = time.monotonic() + 20
    while "On the server" not in backend.get("alice", "/alice/work/c.ics")[2].decode() and time.monotonic() < end:
        time.sleep(0.2)
    assert "SUMMARY:On the server" in backend.get("alice", "/alice/work/c.ics")[2].decode()
    kept = p.call("Accounts", "ListReplaced", "s", aid)
    assert len(kept) == 1 and kept[0]["reason"] == "replaced by a restore" \
        and "On the device" in kept[0]["text"], kept


def test_edit_beats_delete_both_ways(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend, ("a", "Edited here"), ("b", "Edited there"))
    p.call("Accounts", "SetPaused", "sb", aid, True)
    # a: edited on the device, deleted on the server; b: deleted on the device, edited on the server
    p.put(work["href"] + "a.ics", event("a", "Edited here 2", "20261105T000000Z"))
    backend.request("DELETE", "/alice/work/a.ics", user="alice")
    assert p.store("DELETE", work["href"] + "b.ics")[0] in (200, 204)
    backend.put("alice", "/alice/work/b.ics", event("b", "Edited there 2", "20261105T000000Z"))
    t = time.time()
    p.call("Accounts", "SetPaused", "sb", aid, False)
    wait_status(p, aid, synced_after(t))
    _sync(p, aid)
    remote = backend.items("alice", "/alice/work/")
    assert any("SUMMARY:Edited here 2" in x for x in remote.values()), remote
    assert any("SUMMARY:Edited there 2" in x for x in remote.values()), remote
    assert "SUMMARY:Edited here 2" in p.get(work["href"] + "a.ics")[2].decode()
    st, _, body = p.get(work["href"] + "b.ics")
    assert st == 200 and "SUMMARY:Edited there 2" in body.decode()


def test_emptied_on_the_server_keeps_the_items_as_versions(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend, ("e1", "One"), ("e2", "Two"))
    for uid in ("e1", "e2"):
        backend.request("DELETE", "/alice/work/%s.ics" % uid, user="alice")
    _sync(p, aid)
    assert next(c for c in p.call("Store", "ListCollections") if c["href"] == work["href"])["count"] == 0
    kept = p.call("Accounts", "ListReplaced", "s", aid)
    assert sorted(k["uid"] for k in kept) == ["e1", "e2"] and all(k["reason"] == "emptied on the server" for k in kept)


def test_emptied_here_by_the_person_empties_the_server(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend, ("d1", "One"), ("d2", "Two"))
    p.call("Accounts", "SetPaused", "sb", aid, True)
    for uid in ("d1", "d2"):
        assert p.store("DELETE", work["href"] + "%s.ics" % uid)[0] in (200, 204)
    t = time.time()
    p.call("Accounts", "SetPaused", "sb", aid, False)
    wait_status(p, aid, lambda st: synced_after(t)(st) and st["waiting"] == 0)
    assert backend.items("alice", "/alice/work/") == {}


def test_emptied_here_without_deletes_leaves_the_server_alone(pim, backend, certs, made):
    """Items gone from the store without anyone deleting them (lost files): the server's
    stay, and come back."""
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend, ("l1", "One"), ("l2", "Two"))
    p.stop()
    d = os.path.join(p.home, "data", "glassine-pim", "store", "collection-root", "me", work["href"].split("/")[2])
    for n in os.listdir(d):
        if n.endswith(".ics"):
            os.unlink(os.path.join(d, n))
    shutil.rmtree(os.path.join(d, ".Radicale.cache"), ignore_errors=True)
    p.start()
    _sync(p, aid)
    assert len(backend.items("alice", "/alice/work/")) == 2


def test_name_changed_on_both_sides_takes_the_servers(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, work = _linked(p, front, backend)
    p.call("Accounts", "SetPaused", "sb", aid, True)
    rename = ('<?xml version="1.0"?><d:propertyupdate xmlns:d="DAV:"><d:set><d:prop><d:displayname>%s'
              '</d:displayname></d:prop></d:set></d:propertyupdate>')
    assert p.store("PROPPATCH", work["href"], rename % "Mine", {"Content-Type": "application/xml"})[0] == 207
    assert backend.request("PROPPATCH", "/alice/work/", rename % "Office", {"Content-Type": "application/xml"},
                           user="alice")[0] == 207
    t = time.time()
    p.call("Accounts", "SetPaused", "sb", aid, False)
    wait_status(p, aid, synced_after(t), 90)
    _sync(p, aid)
    names = {c["href"]: c["name"] for c in p.call("Store", "ListCollections")}
    assert names[work["href"]] == "Office"


def test_read_only_on_the_server_is_read_only_here(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    backend.mkcalendar("alice", "shared", "Shared")
    backend.put("alice", "/alice/shared/s1.ics", event("s1", "Holiday"))
    backend.read_only(["shared"])
    backend.restart()
    p = pim()
    aid, choose = add_other(p, front)
    assert {c["name"]: c["read_only"] for c in choose["collections"]}["Shared"] is True
    assert choose["defaults"]["event"] != next(c["remote"] for c in choose["collections"] if c["name"] == "Shared")
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    shared = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Shared")
    assert shared["read_only"] is True
    assert p.get(shared["href"] + "s1.ics")[0] == 200          # the sync wrote it
    assert p.put(shared["href"] + "mine.ics", event("mine", "Mine"))[0] == 403   # apps can't
    try:                                                         # nor make it a default
        p.call("Store", "SetDefault", "ss", "event", shared["href"])
        refused = None
    except GLib.Error as e:
        refused = Gio.DBusError.get_remote_error(e)
    assert refused == "org.glassine.Pim1.Error.Invalid"


def test_back_after_the_browser_sign_in_keeps_the_app_password(pim, backend, certs, made):
    front = Front(backend, certs, mode="nextcloud")
    made.append(front)
    p = pim()
    flow = p.call("Accounts", "StartFlow", "s", "nextcloud")
    p.call("Flow", "SubmitAddress", "s", "localhost:%d" % front.port, path=flow)
    wait_state(p, flow, "browser")
    front.grant("alice")
    c = wait_state(p, flow, "choose")
    on = [x["remote"] for x in c["collections"]]
    p.call("Flow", "Choose", "asa{ss}", on, c["defaults"], path=flow)
    wait_state(p, flow, "leaves")
    p.call("Flow", "Back", path=flow)
    assert state(p, flow)["state"] == "choose"
    p.call("Flow", "Choose", "asa{ss}", on, c["defaults"], path=flow)
    wait_state(p, flow, "leaves")
    p.call("Flow", "Confirm", "b", False, path=flow)
    aid = wait_state(p, flow, "done")["account"]
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    assert front.revoked == []


def test_revoked_password_asks_to_sign_in_again(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    backend.set_password("alice", "new-password")
    p.call("Accounts", "SyncNow", "s", aid)
    st = wait_status(p, aid, lambda st: st["state"] == "sign-in")
    assert st["words"] == "Sign in again" and st["action"] == "sign-in"
    flow = p.call("Accounts", "Reconnect", "s", aid)
    s = wait_state(p, flow, "password")
    assert s["user"] == "alice"
    p.call("Flow", "SubmitPassword", "ss", "alice", "new-password", path=flow)
    wait_state(p, flow, "done")
    wait_status(p, aid, lambda st: st["state"] == "synced")
    assert _secret_items(aid) == ["new-password"]


def test_server_refuses_a_large_entry(pim, certs, made):
    d = tempfile.mkdtemp(prefix="pim-remote-")
    backend = Radicale(d, {"alice": PW}, max_size=4000)
    made.append(backend)
    backend.mkcalendar("alice", "work", "Work")
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    work = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid)
    big = event("big", "Sketch", extra="X-GLASSINE-INK:" + "A" * 9000 + "\r\n")
    assert p.put(work["href"] + "big.ics", big)[0] == 201
    st = wait_status(p, aid, lambda st: st["state"] == "not-kept")
    assert st["words"] == "1 entry wasn't accepted: too large"
    refused = p.call("Accounts", "ListRefused", "s", aid)
    assert refused[0]["title"] == "Sketch" and refused[0]["reason"] == "too-large"
    # the entry stays on this device
    assert p.get(work["href"] + "big.ics")[0] == 200


def test_item_too_large_for_the_store_is_refused_at_once(pim, backend, certs, made):
    backend.request("PUT", "/alice/people/big.vcf", CARD.format(uid="big", name="Large Photo",
                    extra="X-PHOTO:" + "A" * 9000 + "\r\n"), {"Content-Type": "text/vcard"}, user="alice")
    backend.request("PUT", "/alice/people/ok.vcf", CARD.format(uid="ok", name="Small", extra=""),
                    {"Content-Type": "text/vcard"}, user="alice")
    front = Front(backend, certs)
    made.append(front)
    p = pim(GLASSINE_PIM_MAX_ITEM="4000")
    aid, _ = add_other(p, front)
    st = wait_status(p, aid, lambda st: st["state"] == "not-kept")
    assert st["words"] == "1 entry wasn't accepted: too large"
    r = p.call("Accounts", "ListRefused", "s", aid)
    assert (r[0]["title"], r[0]["uid"], r[0]["reason"]) == ("Large Photo", "big", "too-large")
    # the rest synced, the large one is still on the server, and the next sync says the same
    people = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "People")
    assert people["count"] == 1
    t = time.time()
    p.call("Accounts", "SyncNow", "s", aid)
    wait_status(p, aid, lambda st: st["state"] == "not-kept" and st["last_sync"] >= t)
    assert backend.request("GET", "/alice/people/big.vcf", user="alice")[0] == 200


def test_server_that_drops_app_data(pim, backend, certs, made):
    front = Front(backend, certs, mode="strip")
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    work = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Work")
    t = time.time()
    p.put(work["href"] + "ink.ics", event("ink", "Ink", extra="X-GLASSINE-INK:QUJD\r\n"))
    st = wait_status(p, aid, lambda st: synced_after(t)(st) and st["notes"])
    assert "doesn't keep app data" in st["notes"][0]
    # the device keeps its app data even when the server's version comes back
    p.call("Accounts", "SyncNow", "s", aid)
    time.sleep(3)
    assert "X-GLASSINE-INK:QUJD" in p.get(work["href"] + "ink.ics")[2].decode()


def test_offline_changes_wait_and_go_out(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    work = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Work")
    front.stop()
    for i in range(3):
        p.put(work["href"] + "w%d.ics" % i, event("w%d" % i, "Waiting %d" % i))
    st = wait_status(p, aid, lambda st: st["state"] == "unreachable")
    assert st["words"] == "Can't reach localhost. Trying again later." and st["waiting"] == 3
    assert len(p.call("Accounts", "ListWaiting", "s", aid)) == 3
    front.restart("good")
    t = time.time()
    p.call("Accounts", "SyncNow", "s", aid)
    wait_status(p, aid, lambda st: synced_after(t)(st) and st["waiting"] == 0)
    assert sum("UID:w" in x for x in backend.items("alice", "/alice/work/").values()) == 3


def test_removed_on_the_server_stays_here(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    backend.put("alice", "/alice/work/x.ics", event("x", "Keep me"))
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    work = next(c for c in p.call("Store", "ListCollections") if c["account"] == aid and c["name"] == "Work")
    assert backend.request("DELETE", "/alice/work/", user="alice")[0] in (200, 204)
    t = time.time()
    p.call("Accounts", "SyncNow", "s", aid)
    st = wait_status(p, aid, synced_after(t))
    assert any("removed on the server" in n for n in st["notes"])
    c = next(c for c in p.call("Store", "ListCollections") if c["href"] == work["href"])
    assert c["account"] == "" and c["count"] == 1


def test_remove_account_keeps_or_deletes_and_never_touches_the_server(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    backend.put("alice", "/alice/work/x.ics", event("x", "Server item"))
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    info = p.call("Accounts", "GetRemovalInfo", "s", aid)
    assert info["waiting"] == 0 and info["collections"] == 2
    n = len(front.requests)
    p.call("Accounts", "Remove", "sb", aid, True)
    assert p.call("Accounts", "ListAccounts") == []
    kept = [c for c in p.call("Store", "ListCollections") if c["name"] == "Work"]
    assert len(kept) == 1 and kept[0]["account"] == "" and kept[0]["count"] == 1
    assert len(front.requests) == n and len(backend.items("alice", "/alice/work/")) == 1
    assert _secret_items(aid) == []
    # a second account removed without keeping takes its collections away
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    p.call("Accounts", "Remove", "sb", aid, False)
    assert not [c for c in p.call("Store", "ListCollections") if c["account"] == aid]
    assert p.call("Store", "GetDefaults")["event"] == "/me/calendar/"
    assert len(backend.items("alice", "/alice/work/")) == 1


def test_import_a_file(pim, tmpdir_short):
    p = pim()
    path = os.path.join(tmpdir_short, "in.ics")
    with open(path, "w", newline="") as f:
        f.write("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r\n"
                "BEGIN:VEVENT\r\nUID:i1\r\nDTSTAMP:20261101T000000Z\r\nDTSTART:20261201T100000Z\r\nSUMMARY:One\r\n"
                "X-GLASSINE-INK:QUJD\r\nEND:VEVENT\r\n"
                "BEGIN:VTODO\r\nUID:i2\r\nDTSTAMP:20261101T000000Z\r\nSUMMARY:Two\r\nEND:VTODO\r\nEND:VCALENDAR\r\n")
    info = p.call("Accounts", "InspectImport", "s", path)
    assert info["kinds"] == ["event", "todo"] and info["count"] == 2
    assert tuple(p.call("Accounts", "Import", "ss", path, "/me/calendar/")) == (2, 0)
    assert tuple(p.call("Accounts", "Import", "ss", path, "/me/calendar/")) == (0, 2)
    report = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
              '<d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"/></c:filter>'
              '</c:calendar-query>')
    body = p.store("REPORT", "/me/calendar/", report, {"Content-Type": "application/xml", "Depth": "1"})[2].decode()
    assert "UID:i1" in body and "UID:i2" in body and "X-GLASSINE-INK:QUJD" in body
    with pytest.raises(Exception) as e:
        p.call("Accounts", "Import", "ss", path, "/me/contacts/")
    assert "doesn't take" in str(e.value)


def test_secrets_never_reach_disk_or_logs(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    secret = PW.encode()
    hits = []
    for root, dirs, files in os.walk(p.home):
        if "keyrings" in root:
            continue
        for f in files:
            path = os.path.join(root, f)
            try:
                with open(path, "rb") as fh:
                    if secret in fh.read():
                        hits.append(path)
            except OSError:
                pass
    assert hits == []
    assert PW not in str(p.call("Accounts", "ListAccounts"))


def test_no_connection_but_to_the_store_and_the_server(pim, backend, certs, made, tmpdir_short):
    """FR-067: the account service and everything it starts connect only to 127.0.0.1 here
    (the store, and the test server the person named)."""
    front = Front(backend, certs)
    made.append(front)
    trace = os.path.join(tmpdir_short, "connect.trace")
    p = pim()
    p.stop()
    p.start(prefix=["strace", "-f", "-qq", "-e", "trace=connect", "-o", trace])
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    p.stop()
    import re
    with open(trace) as f:
        lines = [ln for ln in f if "connect(" in ln]
    inet = [ln for ln in lines if "AF_INET" in ln]
    assert inet, "strace saw no connection at all"
    outside = [ln for ln in inet if not re.search(r'inet_addr\("127\.0\.0\.1"\)|inet_pton\(AF_INET6, "::1"', ln)]
    assert outside == []


def _secret_items(aid=None):
    """The account secrets kept in this session's secret storage (all, or one account's)."""
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import Secret
    s = Secret.Schema.new("org.glassine.Pim1.Account", Secret.SchemaFlags.NONE,
                          {"account": Secret.SchemaAttributeType.STRING})
    items = Secret.password_search_sync(s, {"account": aid} if aid else {}, Secret.SearchFlags.ALL |
                                        Secret.SearchFlags.UNLOCK | Secret.SearchFlags.LOAD_SECRETS, None)
    return sorted(i.get_secret().get_text() for i in items)


# server paths with a space, an umlaut and a literal % (sent percent-encoded, as a server does)
ODD = {"Gemeinsame Kontakte": "Gemeinsame%20Kontakte", "Família Müller": "Fam%C3%ADlia%20M%C3%BCller",
       "100% Team": "100%25%20Team"}


def test_collections_with_spaces_umlauts_and_percent_sync(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    backend.mkaddressbook("alice", ODD["Gemeinsame Kontakte"], "Gemeinsame Kontakte")
    backend.mkcalendar("alice", ODD["Família Müller"], "Família Müller")
    backend.mkcalendar("alice", ODD["100% Team"], "100% Team")
    backend.put("alice", "/alice/%s/c1.vcf" % ODD["Gemeinsame Kontakte"],
                CARD.format(uid="c1", name="Erika Mustermann", extra=""))
    backend.put("alice", "/alice/%s/e1.ics" % ODD["Família Müller"], event("e1", "Abendessen"))
    backend.put("alice", "/alice/%s/t1.ics" % ODD["100% Team"], event("t1", "Retro"))
    p = pim()
    t0 = time.time()
    aid, choose = add_other(p, front)
    remotes = {c["name"]: c["remote"] for c in choose["collections"]}
    # pim keeps the decoded href
    assert remotes["Gemeinsame Kontakte"] == "/alice/Gemeinsame Kontakte/"
    assert remotes["100% Team"] == "/alice/100% Team/"
    st = wait_status(p, aid, synced_after(t0))
    assert st["state"] == "synced"
    mine = {c["name"]: c for c in p.call("Store", "ListCollections") if c["account"] == aid}
    # the server's items came in, each counted
    for name, item in (("Gemeinsame Kontakte", "c1.vcf"), ("Família Müller", "e1.ics"), ("100% Team", "t1.ics")):
        assert p.get(mine[name]["href"] + item)[0] == 200, name
    # every request on the wire was percent-encoded once: no raw space or umlaut, no %25 but the name's own
    paths = [pth for _, pth in front.requests]
    assert not [x for x in paths if " " in x or not x.isascii()], paths
    assert not [x for x in paths if "%25" in x and "100%25%20Team" not in x], paths
    assert not [x for x in paths if "%2520" in x or "%2525" in x], paths
    # a change made here goes out to each of them
    t1 = time.time()
    assert p.put(mine["Gemeinsame Kontakte"]["href"] + "c2.vcf", CARD.format(uid="c2", name="Max", extra=""))[0] == 201
    assert p.put(mine["100% Team"]["href"] + "t2.ics", event("t2", "Planning"))[0] == 201
    wait_status(p, aid, lambda st: synced_after(t1)(st) and st["waiting"] == 0)
    assert any("UID:c2" in t for t in backend.items("alice", "/alice/%s/" % ODD["Gemeinsame Kontakte"]).values())
    assert any("UID:t2" in t for t in backend.items("alice", "/alice/%s/" % ODD["100% Team"]).values())
    # and the server's next change comes in on Sync now (the counts run before pimsync)
    backend.put("alice", "/alice/%s/e2.ics" % ODD["Família Müller"], event("e2", "Kino"))
    t2 = time.time()
    p.call("Accounts", "SyncNow", "s", aid)
    wait_status(p, aid, synced_after(t2))
    assert p.get(mine["Família Müller"]["href"] + "e2.ics")[0] == 200


def test_one_collection_failing_says_which_and_why(pim, backend, certs, made):
    front = Front(backend, certs)
    made.append(front)
    p = pim()
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    front.fail.add("/alice/people/")
    p.call("Accounts", "SyncNow", "s", aid)
    st = wait_status(p, aid, lambda st: st["state"] == "unreachable")
    assert st["words"] == "Can't reach localhost. Trying again later."
    # the logs name the collection and the reason, never the secret
    assert "couldn't count addressbook /alice/people/: PROPFIND /alice/people/: 500" in sync_log(p)
    end = time.monotonic() + 10
    while "sync ended unreachable: addressbook /alice/people/" not in p.read_log() and time.monotonic() < end:
        time.sleep(0.2)
    assert "sync ended unreachable: addressbook /alice/people/: PROPFIND /alice/people/: 500" in p.read_log()
    assert PW not in sync_log(p) and PW not in p.read_log()
