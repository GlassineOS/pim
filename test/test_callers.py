# SPDX-License-Identifier: GPL-2.0-or-later
"""Only Settings changes the account list and reads the lists only its pages show (pim spec
001 FR-020); every app reads the list and the status; a flow answers only the client that
started it."""

import os
import re
import shutil
import subprocess
import sys

import pytest

from gi.repository import Gio, GLib

from conftest import NAME, PATH, Person
# the test servers and the whole connection flow, for a real account (fixtures included)
from test_accounts import Front, add_other, backend, certs, made, pim, wait_status  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")

# each Settings-only method with arguments that get past the arguments' checks
CHANGES = [
    ("StartFlow", "s", ("other",)),
    ("Reconnect", "s", ("a1",)),
    ("Rename", "ss", ("a1", "Work")),
    ("SetPaused", "sb", ("a1", True)),
    ("SyncNow", "s", ("a1",)),
    ("SetDefault", "ss", ("event", "/me/calendar/")),
    ("SetCollectionEnabled", "ssbb", ("a1", "/r/", True, True)),
    ("Remove", "sb", ("a1", True)),
    ("RestoreReplaced", "ss", ("a1", "v1")),
    ("Import", "ss", ("/nonexistent.ics", "/me/calendar/")),
]
# what Settings' pages alone read: Settings-only too
LISTS = [
    ("GetRemovalInfo", "s", ("a1",)),
    ("ListReplaced", "s", ("a1",)),
    ("ListRefused", "s", ("a1",)),
    ("ListWaiting", "s", ("a1",)),
    ("InspectImport", "s", ("/nonexistent.ics",)),
]
# what every client reads
READS = [
    ("ListAccounts", None, ()),
    ("GetAccount", "s", ("a1",)),
]

# a stand-in for the Settings program: calls each method given on the command line, prints the
# D-Bus error name or "ok" for each
CLIENT = """#!{python}
import sys
sys.path.insert(0, {src!r})
from gi.repository import Gio, GLib
conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
for arg in sys.argv[1:]:
    method, sig, *args = arg.split(",")
    params = None
    if sig:
        args = [a == "1" if s == "b" else a for s, a in zip(sig, args)]
        params = GLib.Variant("(" + sig + ")", tuple(args))
    try:
        conn.call_sync({name!r}, {path!r}, {name!r} + ".Accounts", method, params, None, 0, 30000, None)
        print("ok")
    except GLib.Error as e:
        print(Gio.DBusError.get_remote_error(e))
"""


def error_of(p, method, sig, args):
    try:
        p.call("Accounts", method, sig, *args)
    except GLib.Error as e:
        return Gio.DBusError.get_remote_error(e)
    return "ok"


def script(path):
    with open(path, "w") as f:
        f.write(CLIENT.format(python=sys.executable, src=SRC, name=NAME, path=PATH))
    os.chmod(path, 0o755)
    return path


def as_arg(method, sig, args):
    return ",".join([method, sig or ""] + ["1" if a is True else "0" if a is False else a for a in args])


def run(argv, p):
    out = subprocess.run(argv, env=p.env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    return out.stdout.split()


def accounts_file(p):
    path = os.path.join(p.env["XDG_STATE_HOME"], "glassine-pim", "accounts.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def settings_at(make_person, tmpdir_short):
    """A person whose Settings program is a stand-in script in a directory of its own."""
    def make():
        d = os.path.join(tmpdir_short, "bin")
        os.makedirs(d, exist_ok=True)
        prog = script(os.path.join(d, "glassine-settings"))
        return make_person({"GLASSINE_PIM_SETTINGS": prog}), prog
    return make


def test_other_clients_are_refused_every_change_and_list_and_may_read(settings_at):
    p, _ = settings_at()
    defaults = p.call("Store", "GetDefaults")
    before = accounts_file(p)
    for method, sig, args in CHANGES + LISTS:
        assert error_of(p, method, sig, args) == "org.glassine.Pim1.Error.NotAllowed", method
    for method, sig, args in READS:
        assert error_of(p, method, sig, args) != "org.glassine.Pim1.Error.NotAllowed", method
    assert p.call("Accounts", "ListAccounts") == []
    assert p.call("Store", "GetDefaults") == defaults and accounts_file(p) == before
    assert "Version" in p.conn.call_sync(NAME, PATH, "org.freedesktop.DBus.Properties", "GetAll",
                                         GLib.Variant("(s)", ("org.glassine.Pim1.Accounts",)), None, 0, -1,
                                         None).unpack()[0]


def test_every_client_picks_the_defaults(settings_at):
    """An app's own setting picks where its new items go (FR-011; planner spec 002 FR-002)."""
    p, _ = settings_at()
    got = p.subscribe("Store", "DefaultsChanged")
    st, _, _ = p.store("MKCALENDAR", "/me/work/")
    assert st == 201
    p.call("Store", "SetDefault", "ss", "todo", "/me/work/")
    assert p.call("Store", "GetDefaults")["todo"] == "/me/work/"
    assert p.pump(5, until=lambda: any(d[0]["todo"] == "/me/work/" for d in got)), got
    for kind, href in (("event", "/me/contacts/"), ("meeting", "/me/calendar/"), ("todo", "/me/none/")):
        try:
            p.call("Store", "SetDefault", "ss", kind, href)
            err = "ok"
        except GLib.Error as e:
            err = Gio.DBusError.get_remote_error(e)
        assert err == "org.glassine.Pim1.Error.Invalid", (kind, href)
    assert p.call("Store", "GetDefaults")["todo"] == "/me/work/"


def test_settings_may_change(settings_at):
    p, prog = settings_at()
    out = run([prog] + [as_arg(*c) for c in CHANGES], p)
    assert "org.glassine.Pim1.Error.NotAllowed" not in out, out
    assert out[0] == "ok" and out[5] == "ok", out          # StartFlow, SetDefault
    assert out[1] == "org.glassine.Pim1.Error.NotFound", out  # Reconnect of no such account
    # started by its interpreter by hand, it is the same program
    assert run([sys.executable, prog, as_arg(*CHANGES[5])], p) == ["ok"]


def test_settings_may_read_the_lists(settings_at, tmpdir_short):
    p, prog = settings_at()
    path = os.path.join(tmpdir_short, "in.vcf")
    with open(path, "w", newline="") as f:
        f.write("BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Ada\r\nN:Ada;;;;\r\nEND:VCARD\r\n")
    lists = LISTS[:-1] + [("InspectImport", "s", (path,))]
    out = run([prog] + [as_arg(*c) for c in lists], p)
    # no account a1 here: the account's lists say so, the file is read
    assert out == ["org.glassine.Pim1.Error.NotFound"] * 4 + ["ok"], out


def gdbus(p, method, *args):
    """A call from a client that is not Settings (a compiled program of its own): its error
    name, or what it answered."""
    r = subprocess.run([shutil.which("gdbus"), "call", "--session", "--dest", NAME, "--object-path", PATH,
                        "--method", NAME + ".Accounts." + method] + list(args),
                       env=p.env, capture_output=True, text=True, timeout=60)
    if r.returncode == 0:
        return r.stdout
    return "org.glassine.Pim1.Error.NotAllowed" if "org.glassine.Pim1.Error.NotAllowed" in r.stderr else r.stderr


def test_the_lists_of_a_real_account_answer_only_settings(pim, backend, certs, made, tmpdir_short):
    front = Front(backend, certs)
    made.append(front)
    p = pim()               # the tests' own Python is Settings here (conftest)
    aid, _ = add_other(p, front)
    wait_status(p, aid, lambda st: st["state"] == "synced" and st["last_sync"] > 0)
    path = os.path.join(tmpdir_short, "in.vcf")
    with open(path, "w", newline="") as f:
        f.write("BEGIN:VCARD\r\nVERSION:3.0\r\nUID:c1\r\nFN:Ada\r\nN:Ada;;;;\r\nEND:VCARD\r\n")
    for method, arg in (("GetRemovalInfo", aid), ("ListReplaced", aid), ("ListRefused", aid),
                        ("ListWaiting", aid), ("InspectImport", path)):
        assert gdbus(p, method, arg) == "org.glassine.Pim1.Error.NotAllowed", method
    # Settings gets them
    info = p.call("Accounts", "GetRemovalInfo", "s", aid)
    assert info["waiting"] == 0 and info["collections"] == 2
    assert p.call("Accounts", "ListReplaced", "s", aid) == []
    assert p.call("Accounts", "ListRefused", "s", aid) == []
    assert p.call("Accounts", "ListWaiting", "s", aid) == []
    info = p.call("Accounts", "InspectImport", "s", path)
    assert info["kinds"] == ["contact"] and info["count"] == 1
    # the other client still reads the list and the status, the counts included
    assert aid in gdbus(p, "ListAccounts")
    seen = gdbus(p, "GetAccount", aid)
    assert re.search(r"'waiting': <(int64 )?0>", seen) and re.search(r"'refused': <(int64 )?0>", seen), seen


def test_a_copy_or_another_script_is_not_settings(settings_at, tmpdir_short):
    p, prog = settings_at()
    copy = os.path.join(tmpdir_short, "glassine-settings")
    shutil.copy(prog, copy)
    assert run([copy, as_arg(*CHANGES[5])], p) == ["org.glassine.Pim1.Error.NotAllowed"]
    # the interpreter's own option before the script: not started by its #! line
    assert run([sys.executable, "-u", prog, as_arg(*CHANGES[5])], p) == ["org.glassine.Pim1.Error.NotAllowed"]
    # a symlink to it runs the same file
    link = os.path.join(tmpdir_short, "settings-link")
    os.symlink(prog, link)
    assert run([link, as_arg(*CHANGES[5])], p) == ["ok"]


def test_a_compiled_settings_program(make_person):
    gdbus, dbus_send = shutil.which("gdbus"), shutil.which("dbus-send")
    p = make_person({"GLASSINE_PIM_SETTINGS": gdbus})
    call = [gdbus, "call", "--session", "--dest", NAME, "--object-path", PATH,
            "--method", NAME + ".Accounts.SetDefault", "event", "/me/calendar/"]
    assert subprocess.run(call, env=p.env, capture_output=True, timeout=60).returncode == 0
    r = subprocess.run([dbus_send, "--session", "--print-reply", "--dest=" + NAME, PATH,
                        NAME + ".Accounts.SetDefault", "string:event", "string:/me/calendar/"],
                       env=p.env, capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "NotAllowed" in r.stderr


def test_a_flow_answers_only_who_started_it(person):
    flow = person.call("Accounts", "StartFlow", "s", "other")
    other = Gio.DBusConnection.new_for_address_sync(
        person.env["DBUS_SESSION_BUS_ADDRESS"],
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
    for method, params in (("GetState", None), ("SubmitAddress", GLib.Variant("(s)", ("localhost",))),
                           ("Cancel", None)):
        with pytest.raises(GLib.Error) as e:
            other.call_sync(NAME, flow, "org.glassine.Pim1.Flow", method, params, None, 0, 30000, None)
        assert Gio.DBusError.get_remote_error(e.value) == "org.glassine.Pim1.Error.NotAllowed"
    assert person.call("Flow", "GetState", path=flow)["state"] == "address"
    person.call("Flow", "Cancel", path=flow)
    assert person.call("Flow", "GetState", path=flow)["state"] == "cancelled"
    other.close_sync(None)


def test_installed_path_is_the_settings_program(tmpdir_short):
    env = dict(os.environ)
    env.pop("GLASSINE_PIM_SETTINGS", None)
    dest = os.path.join(tmpdir_short, "dest")
    subprocess.run(["make", "-C", ROOT, "install", "DESTDIR=" + dest, "PREFIX=/opt/x"], env=env,
                   check=True, capture_output=True)
    out = subprocess.run([sys.executable, "-c", "import glassine_pim.caller as c; print(c.programs())"],
                         env=dict(env, PYTHONPATH=os.path.join(dest, "opt/x/lib/glassine-pim")),
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == "['/opt/x/bin/glassine-settings']"
