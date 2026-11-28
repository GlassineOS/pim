# SPDX-License-Identifier: GPL-2.0-or-later
"""Who is calling: whether a bus client is Settings (pim spec 001 FR-020, only Settings
changes the account list).

A client is Settings when the program its process runs is one of the Settings programs: its
executable is that file (a compiled program), or its executable is the interpreter named on
that file's ``#!`` line and the script it was started with is that file (Settings is a
Python script). Files are compared by device and inode, the caller's paths resolved inside
its own root and working directory, so a copy or a file of the same name elsewhere is not
Settings. The verdict is kept per unique bus name: the bus never gives a name out twice.

This tells apps of the person apart, not people: any program the person runs can start the
real Settings with code of its own injected, or change the account list on disk directly. See
README "Who may change accounts"."""

import os
import shlex
import shutil

from gi.repository import GLib

# the installed Settings program (GlassineOS/shell); `make install` puts in the path
INSTALLED = "@SETTINGS@"
DEFAULT = "/usr/bin/glassine-settings"


def programs():
    """The Settings programs: GLASSINE_PIM_SETTINGS (paths split by ":"; the host tests set
    it) or the installed one."""
    env = os.environ.get("GLASSINE_PIM_SETTINGS")
    if env:
        return [p for p in env.split(":") if p]
    return [DEFAULT if INSTALLED.startswith("@") else INSTALLED]


def _id(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _interpreter(path):
    """The ``#!`` line of a script as a list (interpreter first, then its argument), or None."""
    try:
        with open(path, "rb") as f:
            first = f.readline(256)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    words = shlex.split(first[2:].decode("utf-8", "replace").strip())
    if not words:
        return None
    if os.path.basename(words[0]) == "env" and len(words) > 1:
        found = shutil.which(words[1])
        return [found] + words[2:] if found else None
    # the kernel passes everything after the interpreter as one argument
    return [words[0]] + ([" ".join(words[1:])] if len(words) > 1 else [])


def _inside(pid, path):
    """A path the process gave, as this process reaches it (its root, its working directory)."""
    if not os.path.isabs(path):
        path = os.path.join(os.readlink("/proc/%d/cwd" % pid), path)
    return os.path.join("/proc/%d/root" % pid, path.lstrip("/"))


def runs(pid, program):
    """Whether process pid runs the program at path ``program``."""
    want = _id(program)
    if want is None:
        return False
    exe = _id("/proc/%d/exe" % pid)
    if exe is None:
        return False
    if exe == want:
        return True
    shebang = _interpreter(program)
    if not shebang or _id(shebang[0]) != exe:
        return False
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            argv = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0")[:-1]]
    except OSError:
        return False
    # started through the #! line: interpreter, its argument (if any), the script
    i = len(shebang)
    if len(argv) <= i or argv[1:i] != shebang[1:]:
        return False
    try:
        return _id(_inside(pid, argv[i])) == want
    except OSError:
        return False


class Callers:
    """The verdict for each unique bus name that called."""

    def __init__(self, conn):
        self.conn = conn
        self.known = {}

    def pid(self, sender):
        r = self.conn.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                                "GetConnectionUnixProcessID", GLib.Variant("(s)", (sender,)),
                                GLib.VariantType("(u)"), 0, 5000, None)
        return r.unpack()[0]

    def is_settings(self, sender):
        if not sender:
            return False
        if sender not in self.known:
            try:
                pid = self.pid(sender)
                self.known[sender] = any(runs(pid, p) for p in programs())
            except GLib.Error:
                return False        # gone already, or the bus wouldn't say: not Settings
        return self.known[sender]
