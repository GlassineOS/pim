# SPDX-License-Identifier: GPL-2.0-or-later
"""A person for each test: own home, own account service, the session bus of test/session.sh
(or a bus of its own, for a second person)."""

import base64
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
sys.path.insert(0, SRC)

import gi  # noqa: E402

from gi.repository import Gio, GLib  # noqa: E402

NAME, PATH = "org.glassine.Pim1", "/org/glassine/Pim1"


def http(method, url, user=None, password=None, body=None, headers=None):
    """(status, headers, body bytes); no exception for HTTP errors."""
    h = dict(headers or {})
    if user is not None:
        h["Authorization"] = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()
    data = body.encode() if isinstance(body, str) else body
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


class Person:
    def __init__(self, tmp, env_extra=None, bus_address=None):
        self.home = tmp
        self.env = dict(os.environ)
        for k, sub in (("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state"), ("XDG_CONFIG_HOME", "config"),
                       ("XDG_CACHE_HOME", "cache")):
            self.env[k] = os.path.join(tmp, sub)
        self.env["XDG_RUNTIME_DIR"] = os.path.join(tmp, "run")
        os.makedirs(self.env["XDG_RUNTIME_DIR"], mode=0o700)
        self.env["HOME"] = tmp
        self.env["PYTHONPATH"] = SRC
        self.env["GLASSINE_PIM_STORE_IDLE"] = "300"
        # the tests' own process stands in for Settings (FR-020): every program of this Python
        # counts; test_callers.py sets real Settings programs
        self.env["GLASSINE_PIM_SETTINGS"] = os.path.realpath(sys.executable)
        if bus_address:
            self.env["DBUS_SESSION_BUS_ADDRESS"] = bus_address
        self.env.update(env_extra or {})
        self.proc = None
        self.conn = Gio.DBusConnection.new_for_address_sync(
            self.env["DBUS_SESSION_BUS_ADDRESS"],
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        self.log = open(os.path.join(tmp, "daemon.log"), "ab")

    def start(self, prefix=None):
        # a session of its own, so stop() reaches the daemon under a wrapper (strace) too
        self.proc = subprocess.Popen((prefix or []) + [sys.executable, "-m", "glassine_pim.daemon"], env=self.env,
                                     stdout=self.log, stderr=self.log, start_new_session=True)
        self.wait_name()
        return self

    def wait_name(self, timeout=15):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = self.conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                    "NameHasOwner", GLib.Variant("(s)", (NAME,)), None, 0, -1, None)
            if r.unpack()[0]:
                return
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError("the account service ended: " + self.read_log())
            time.sleep(0.05)
        raise TimeoutError("org.glassine.Pim1 didn't appear")

    def read_log(self):
        self.log.flush()
        with open(os.path.join(self.home, "daemon.log"), encoding="utf-8", errors="replace") as f:
            return f.read()

    def stop(self):
        if self.proc and self.proc.poll() is None:
            import signal
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.proc = None
        # the name is released with the process; wait so a restart can own it
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                r = self.conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                        "NameHasOwner", GLib.Variant("(s)", (NAME,)), None, 0, -1, None)
            except GLib.Error:
                break       # that person's bus is gone already
            if not r.unpack()[0]:
                break
            time.sleep(0.05)

    def call(self, iface, method, sig=None, *args, path=PATH, timeout=60000):
        params = GLib.Variant("(" + sig + ")", args) if sig else None
        r = self.conn.call_sync(NAME, path, "org.glassine.Pim1." + iface, method, params, None, 0, timeout, None)
        out = r.unpack()
        return out[0] if len(out) == 1 else out

    def access(self):
        return self.call("Store", "GetAccess")

    def store(self, method, href, body=None, headers=None, user="me", password=None):
        url, _, pw = self.access()
        base = url.split("/me/")[0]
        return http(method, base + href, user, password if password is not None else pw, body, headers)

    def put(self, href, text, **kw):
        return self.store("PUT", href, text, {"Content-Type": "text/calendar" if "VCALENDAR" in text
                                              else "text/vcard"}, **kw)

    def get(self, href, **kw):
        return self.store("GET", href, **kw)

    def subscribe(self, iface, signal_name):
        got = []

        def cb(conn, sender, path, iface_, sig, params):
            got.append(params.unpack())

        self.conn.signal_subscribe(NAME, "org.glassine.Pim1." + iface, signal_name, PATH, None,
                                   Gio.DBusSignalFlags.NONE, cb)
        return got

    def pump(self, seconds=0.0, until=None):
        ctx = GLib.MainContext.default()
        end = time.monotonic() + seconds
        while True:
            while ctx.pending():
                ctx.iteration(False)
            if until is not None and until():
                return True
            if time.monotonic() >= end:
                return until() if until is not None else True
            time.sleep(0.02)


@pytest.fixture
def tmpdir_short():
    d = tempfile.mkdtemp(prefix="pim-")
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def person(tmpdir_short):
    p = Person(tmpdir_short)
    p.start()
    yield p
    p.stop()


@pytest.fixture
def make_person():
    made = []

    def make(env_extra=None, bus_address=None, start=True):
        d = tempfile.mkdtemp(prefix="pim-")
        p = Person(d, env_extra, bus_address)
        if start:
            p.start()
        made.append((p, d))
        return p

    yield make
    for p, d in made:
        p.stop()
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def other_bus():
    """A second session bus, for a second person on the same device."""
    home = tempfile.mkdtemp(prefix="pim-other-")
    p = subprocess.Popen(["dbus-daemon", "--session", "--print-address=1", "--nofork"],
                         stdout=subprocess.PIPE, text=True)
    addr = p.stdout.readline().strip()
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=addr, HOME=home, XDG_DATA_HOME=home + "/data",
               XDG_RUNTIME_DIR=home)
    os.chmod(home, 0o700)
    subprocess.run(["gnome-keyring-daemon", "--unlock", "--components=secrets"], input=b"other-login",
                   env=env, capture_output=True, check=True)
    yield addr
    p.terminate()
    p.wait()
    shutil.rmtree(home, ignore_errors=True)
