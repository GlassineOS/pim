# SPDX-License-Identifier: GPL-2.0-or-later
"""The person's secret storage through the Secret Service interface (decision 0018), with
libsecret. Nothing here writes a secret anywhere else."""

import gi

gi.require_version("Secret", "1")
from gi.repository import Gio, GLib, Secret  # noqa: E402

TIMEOUT = 10  # seconds; a locked storage may wait for a prompt nobody answers

STORE = Secret.Schema.new("org.glassine.Pim1.Store", Secret.SchemaFlags.NONE,
                          {"user": Secret.SchemaAttributeType.STRING})
ACCOUNT = Secret.Schema.new("org.glassine.Pim1.Account", Secret.SchemaFlags.NONE,
                            {"account": Secret.SchemaAttributeType.STRING})
# Evolution Data Server looks up a source's password by its uid under this schema.
EDS = Secret.Schema.new("org.gnome.Evolution.Data.Source", Secret.SchemaFlags.DONT_MATCH_NAME,
                        {"e-source-uid": Secret.SchemaAttributeType.STRING})


class Unavailable(Exception):
    """No secret storage, or it is locked."""


def _call(start, finish, *args):
    """Run one asynchronous libsecret call to its end, at most TIMEOUT seconds."""
    ctx = GLib.MainContext.new()
    ctx.push_thread_default()
    cancel = Gio.Cancellable()
    out = {}

    def done(src, res, _data=None):
        try:
            out["value"] = finish(res)
        except GLib.Error as e:
            out["error"] = e.message

    try:
        start(*args, cancel, done, None)
        timer = GLib.timeout_source_new_seconds(TIMEOUT)
        timer.set_callback(lambda *_: (cancel.cancel(), False)[1])
        timer.attach(ctx)
        while not out:
            ctx.iteration(True)
        timer.destroy()
    finally:
        ctx.pop_thread_default()
    if "error" in out:
        raise Unavailable(out["error"])
    return out["value"]


def lookup(schema, attrs):
    return _call(Secret.password_lookup, Secret.password_lookup_finish, schema, attrs)


def store(schema, attrs, label, secret):
    ok = _call(Secret.password_store, Secret.password_store_finish, schema, attrs,
               Secret.COLLECTION_DEFAULT, label, secret)
    if not ok:
        raise Unavailable("the secret wasn't kept")


def clear(schema, attrs):
    return _call(Secret.password_clear, Secret.password_clear_finish, schema, attrs)
