# SPDX-License-Identifier: GPL-2.0-or-later
"""Exporting objects on the session bus from the interface description in
``data/org.glassine.Pim1.xml`` (the contract), with Gio."""

import os

from gi.repository import Gio, GLib

NAME = "org.glassine.Pim1"
PATH = "/org/glassine/Pim1"
ERROR = "org.glassine.Pim1.Error"
ASYNC = object()  # a handler that answers later through its invocation


class Error(Exception):
    """A D-Bus error ``org.glassine.Pim1.Error.<code>`` with plain words."""

    def __init__(self, code, words):
        super().__init__(words)
        self.code, self.words = code, words


NOT_ALLOWED = Error("NotAllowed", "Only Settings changes accounts.")


def xml_path():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "data", NAME + ".xml"),
              os.path.join(here, "..", "..", "data", NAME + ".xml")):
        if os.path.exists(p):
            return p
    raise FileNotFoundError(NAME + ".xml")


_NODE = None


def node():
    global _NODE
    if _NODE is None:
        with open(xml_path(), encoding="utf-8") as f:
            _NODE = Gio.DBusNodeInfo.new_for_xml(f.read())
    return _NODE


def interface(name):
    return node().lookup_interface(name)


def out_signature(info, method):
    m = info.lookup_method(method)
    return "(" + "".join(a.signature for a in m.out_args) + ")"


def reply(invocation, info, method, value):
    sig = out_signature(info, method)
    if sig == "()":
        invocation.return_value(None)
        return
    if len(info.lookup_method(method).out_args) == 1:
        value = (value,)
    invocation.return_value(GLib.Variant(sig, tuple(value)))


def fail(invocation, err):
    if isinstance(err, Error):
        invocation.return_dbus_error("%s.%s" % (ERROR, err.code), err.words)
    else:
        invocation.return_dbus_error(ERROR + ".Failed", "Something went wrong: %s" % err)


class Exported:
    """Registers ``handler``'s methods (named as on the bus) for one interface at a path.
    Properties come from ``handler.properties()`` (a dict of name -> GLib.Variant).
    ``allow(sender, method)``, when given, is asked before each call; a call it refuses (False,
    or a NotAllowed Error raised with words of its own) fails with NotAllowed."""

    def __init__(self, conn, path, iface_name, handler, allow=None):
        self.conn, self.path, self.handler, self.allow = conn, path, handler, allow
        self.info = interface(iface_name)
        self.iface = iface_name
        self.reg = conn.register_object(path, self.info, self._call, self._get, None)

    def _call(self, conn, sender, path, iface, method, params, invocation):
        try:
            if self.allow and not self.allow(sender, method):
                raise NOT_ALLOWED
            res = getattr(self.handler, method)(*params.unpack(), invocation=invocation)
        except Error as e:
            fail(invocation, e)
            return
        except Exception as e:  # noqa: BLE001 -- a bug must answer, not hang the caller
            import traceback
            traceback.print_exc()
            fail(invocation, e)
            return
        if res is ASYNC:
            return
        reply(invocation, self.info, method, res)

    def _get(self, conn, sender, path, iface, prop):
        return self.handler.properties().get(prop)

    def emit(self, signal, sig, *args):
        self.conn.emit_signal(None, self.path, self.iface, signal,
                              GLib.Variant("(" + sig + ")", tuple(args)) if sig else None)

    def unregister(self):
        if self.reg:
            self.conn.unregister_object(self.reg)
            self.reg = 0


def v(value):
    """A Python value as a GLib.Variant for an a{sv} dict."""
    if isinstance(value, GLib.Variant):
        return value
    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("x", value)
    if isinstance(value, float):
        return GLib.Variant("d", value)
    if isinstance(value, str):
        return GLib.Variant("s", value)
    if isinstance(value, dict):
        return GLib.Variant("a{sv}", {k: v(x) for k, x in value.items()})
    if isinstance(value, (list, tuple)):
        if all(isinstance(x, str) for x in value):
            return GLib.Variant("as", list(value))
        return GLib.Variant("aa{sv}", [{k: v(y) for k, y in x.items()} for x in value])
    raise TypeError(type(value))


def dictv(d):
    return {k: v(x) for k, x in d.items() if x is not None}
