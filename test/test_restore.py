# SPDX-License-Identifier: GPL-2.0-or-later
"""A restore during a running sync (issue #8), at the account service's own level: the restore
is queued behind the sync instead of writing into the store under it, and a sync asked for
while a restore writes waits for the restore. The store is a fake here; the end to end of a
restore after a sync is in test_accounts.py."""

import os

from gi.repository import GLib

from glassine_pim import accounts as accounts_mod
from glassine_pim import bus, paths
from glassine_pim.sync import resolve


def ev(summary):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//test//EN\r\nBEGIN:VEVENT\r\nUID:c\r\n"
            "SUMMARY:%s\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n" % summary)


KEPT = ev("On the server")
CURRENT = ev("On the device")
HREF = "/me/work/c.ics"


class FakeStore:
    """The store manager, as far as these paths use it."""

    def meta(self):
        return {"collections": {}, "defaults": {}}

    def save_meta(self, meta):
        pass

    def defaults(self):
        return {}

    def collections_changed(self):
        pass


class FakeClient:
    """accounts.StoreClient: the store's items, in memory."""

    items = {}
    puts = []
    deletes = []

    def __init__(self, store, user="me"):
        pass

    def request(self, method, href, body=None, headers=None):
        if method == "DELETE":
            FakeClient.items.pop(href, None)
            FakeClient.deletes.append(href)
            return 204, {}, b""
        assert method == "PUT", method
        FakeClient.items[href] = body
        FakeClient.puts.append((href, body))
        return 204, {}, b""


class FakeDaemon:
    """run_store_job: inline, or held until run_deferred() asks for it."""

    def __init__(self):
        self.jobs = []
        self.deferred = False
        self.modules = []

    def run_store_job(self, job, after):
        if self.deferred:
            self.jobs.append((job, after))
            return
        self._one(job, after)

    def run_deferred(self):
        job, after = self.jobs.pop(0)
        self._one(job, after)

    @staticmethod
    def _one(job, after):
        try:
            res, err = job(), None
        except Exception as e:  # noqa: BLE001 -- handed to after(), as the real one does
            res, err = None, e
        after(res, err)

    def emit(self, *args):
        pass


class FakeProc:
    """A running sync's process, as far as remove() uses it."""

    def __init__(self):
        self.terminated = False

    def terminate(self):
        self.terminated = True


class FakeNet:
    online = True


def make_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    paths.ensure(os.path.join(paths.state_dir(), "waiting"))
    a = object.__new__(accounts_mod.Accounts)
    a.d = FakeDaemon()
    a.store = FakeStore()
    a.state = paths.state_dir()
    a.path = os.path.join(a.state, "accounts.json")
    a.data = {"order": ["a1"], "accounts": {"a1": {"links": [], "last": {}}}}
    a.running = {}
    a.rerun = set()
    a.restoring = set()
    a.pending_restores = {}
    a.removing = set()
    a.removal_after_restore = {}
    a.timers = {}
    a.periodic = {}
    a.progress = {}
    a.status_sent = {}
    a.status_pending = {}
    a.net = FakeNet()
    FakeClient.items = {HREF: CURRENT}
    FakeClient.puts = []
    FakeClient.deletes = []
    monkeypatch.setattr(accounts_mod.secrets, "clear", lambda *args: None)
    monkeypatch.setattr(accounts_mod, "StoreClient", FakeClient)
    monkeypatch.setattr(accounts_mod, "_find_uid",
                        lambda sc, coll, uid, typ: (coll + "c.ics", FakeClient.items.get(coll + "c.ics")))
    return a


def kept_version(a, text=KEPT):
    return resolve.save_version(a.versions_dir("a1"), "/me/work/", text, "server")


def test_restore_waits_behind_a_running_sync(tmp_path, monkeypatch):
    a = make_accounts(tmp_path, monkeypatch)
    vid = kept_version(a)
    a.running["a1"] = object()                 # a sync of this account is running
    done = []
    a.restore("a1", vid, done.append)
    assert done == [] and FakeClient.puts == [] and FakeClient.items[HREF] == CURRENT
    assert a.pending_restores["a1"]
    # the sync ends: running is cleared, then _finished runs (as the child watch calls it)
    a.running.pop("a1")
    a._finished("a1", {"outcome": "ok"}, 0, {})
    assert FakeClient.items[HREF] == KEPT
    assert done == [None]
    kept = a.list_replaced("a1")
    assert len(kept) == 1 and kept[0]["reason"] == "replaced by a restore" and CURRENT in kept[0]["text"]


def test_sync_asked_for_during_a_restore_runs_after_it(tmp_path, monkeypatch):
    a = make_accounts(tmp_path, monkeypatch)

    def no_storage(*args):
        raise accounts_mod.secrets.Unavailable("no secret storage in this test")

    monkeypatch.setattr(accounts_mod.secrets, "lookup", no_storage)
    vid = kept_version(a)
    a.d.deferred = True                        # the restore's store write is in flight
    done = []
    a.restore("a1", vid, done.append)
    assert a.restoring == {"a1"} and done == [] and FakeClient.puts == []
    a.sync("a1")                               # would read the item mid-restore: it must wait
    assert a.running == {} and a.rerun == {"a1"} and a.periodic == {}
    a.d.run_deferred()                         # the write lands; the sync is asked for now
    assert done == [None] and FakeClient.items[HREF] == KEPT and a.rerun == set()
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)
    # the deferred sync ran (and found no secret storage, so it scheduled a retry)
    assert a.periodic.get("a1")


def test_restore_queued_then_account_gone_is_answered(tmp_path, monkeypatch):
    a = make_accounts(tmp_path, monkeypatch)
    vid = kept_version(a)
    a.running["a1"] = object()
    done = []
    a.restore("a1", vid, done.append)
    a.data["accounts"].pop("a1")               # the account is removed before the sync ends
    a.running.pop("a1")
    a._finished("a1", {"outcome": "ok"}, 0, {})
    assert FakeClient.puts == [] and len(done) == 1
    assert isinstance(done[0], bus.Error) and done[0].code == "NotFound"
    assert a.pending_restores == {}


def test_remove_answers_a_queued_restore_before_the_ended_sync_can_start_it(tmp_path, monkeypatch):
    """The reviewer's interleave: remove() terminates the sync, and that sync's _finished runs
    before the removal job's after(). The queued restore is answered at remove() itself, so
    _finished finds nothing to promote into a PUT racing the collection DELETE."""
    a = make_accounts(tmp_path, monkeypatch)
    a.data["accounts"]["a1"]["links"] = [{"local": "/me/work/"}]
    a.d.deferred = True                        # the removal's DELETE job waits to be run by hand
    vid = kept_version(a)
    a.running["a1"] = FakeProc()               # a sync of this account is running
    done = []
    a.restore("a1", vid, done.append)
    assert a.pending_restores["a1"]
    removed = []
    a.remove("a1", False, removed.append)      # terminates the sync, submits the DELETE job
    assert len(done) == 1 and isinstance(done[0], bus.Error) and done[0].code == "NotFound"
    assert a.pending_restores == {} and FakeClient.puts == [] and FakeClient.deletes == []
    a.running.pop("a1")
    a._finished("a1", {"outcome": "ok"}, 0, {})   # the terminated sync ends, before after()
    assert FakeClient.puts == [] and a.restoring == set()
    a.d.run_deferred()                         # now the removal's own job and after()
    assert FakeClient.deletes == ["/me/work/"] and removed == [None]
    assert "a1" not in a.data["accounts"] and a.removing == set()


def test_remove_waits_for_a_restore_already_writing(tmp_path, monkeypatch):
    """A restore already in flight when remove() is called: its PUT lands first, and only then
    does the removal's DELETE job start -- the two store threads never race."""
    a = make_accounts(tmp_path, monkeypatch)
    a.data["accounts"]["a1"]["links"] = [{"local": "/me/work/"}]
    a.d.deferred = True                        # store jobs run only when run_deferred() asks
    vid = kept_version(a)
    done = []
    a.restore("a1", vid, done.append)          # in flight: its job is the only one queued
    removed = []
    a.remove("a1", False, removed.append)
    assert len(a.d.jobs) == 1 and FakeClient.puts == [] and FakeClient.deletes == []
    a.d.run_deferred()                         # the restore's PUT lands; the removal starts now
    assert done == [None] and FakeClient.items[HREF] == KEPT and FakeClient.deletes == []
    assert len(a.d.jobs) == 1
    a.d.run_deferred()                         # the removal's DELETEs, then its after()
    assert FakeClient.deletes == ["/me/work/"] and removed == [None]
    assert "a1" not in a.data["accounts"]


def test_a_restore_calling_back_with_an_error_still_advances_the_queue(tmp_path, monkeypatch):
    """A restore whose done() raises (its caller is gone): the exception is swallowed and logged
    by _restore_done, and the restore queued behind it still runs."""
    a = make_accounts(tmp_path, monkeypatch)
    a.d.deferred = True
    first, second = kept_version(a), kept_version(a)

    def gone(err):
        raise RuntimeError("the caller is gone")

    a.restore("a1", first, gone)               # in flight
    done = []
    a.restore("a1", second, done.append)       # queued behind it
    a.d.run_deferred()                         # first lands; answering it raises; queue moves on
    assert a.restoring == {"a1"} and done == []
    a.d.run_deferred()
    assert done == [None] and FakeClient.items[HREF] == KEPT


def test_a_long_queued_restore_is_answered_as_accepted_not_left_to_time_out(tmp_path, monkeypatch):
    """A restore queued behind a long sync: once it has waited RESTORE_WAIT_ANSWER its caller is
    answered (accepted) instead of the call being left open past Settings' 120s timeout -- and the
    restore itself still lands, exactly once, when the sync ends."""
    a = make_accounts(tmp_path, monkeypatch)
    vid = kept_version(a)
    a.running["a1"] = object()
    done = []
    a.restore("a1", vid, done.append)
    entry = a.pending_restores["a1"][0]
    assert a._answer_queued_restore("a1", entry) is False   # the wait timer fires
    assert done == [None] and FakeClient.puts == []
    a.running.pop("a1")
    a._finished("a1", {"outcome": "ok"}, 0, {})
    assert FakeClient.items[HREF] == KEPT and done == [None]   # landed, answered once
