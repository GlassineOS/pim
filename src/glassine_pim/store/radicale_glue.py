# SPDX-License-Identifier: GPL-2.0-or-later
"""The store's server is Radicale, embedded. Here: its configuration, our authentication and
rights, and the one change to how it keeps items: verbatim.

Radicale parses every item with vobject and stores what vobject writes back. That changes
app-only properties (``X-A:a\\,b,c`` loses ``,c``; ``;`` in a value gets escaped;
``ENCODING=BASE64`` on an X- property is refused) when an item is uploaded and again whenever
its cache is rebuilt. Decision 0017 and FR-005 ask the store to keep every property unchanged,
so the text a client sent is what is stored, served and hashed for its ETag; vobject is still
used to check the item and to answer queries."""

import hashlib
import hmac
import json
import os
import threading

import radicale
import radicale.config
import radicale.item
from radicale import pathutils
from radicale.auth import BaseAuth
from radicale.rights import BaseRights

PRINCIPAL = "me"        # the person's store has one principal; its path is /me/
USERS = ("me", "sync")  # me: every client of the person; sync: the sync engine and the system


def verbatim():
    """Keep the uploaded text of a single item (see the module's description)."""
    item = radicale.item
    if getattr(item, "_glassine_verbatim", False):
        return
    read_components = item.read_components
    serialize = item.Item.serialize

    def read_components_verbatim(s):
        comps = read_components(s)
        if len(comps) == 1:
            # vobject's own __setattr__ would turn the name into a property
            object.__setattr__(comps[0], "_glassine_raw", s)
        return comps

    def serialize_verbatim(self):
        if self._text is None and self._vobject_item is not None:
            raw = self._vobject_item.__dict__.get("_glassine_raw")
            if raw is not None:
                self._text = raw
        return serialize(self)

    item.read_components = read_components_verbatim
    item.Item.serialize = serialize_verbatim
    item._glassine_verbatim = True


def password_hash(salt, password):
    # The passwords are 256-bit random values made by the system, so one keyed hash is enough.
    return hashlib.sha256(bytes.fromhex(salt) + password.encode()).hexdigest()


class _Cached:
    """A JSON file re-read when it changes."""

    def __init__(self, path, default):
        self.path, self.default, self.stamp, self.value = path, default, None, default

    def get(self):
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return self.default
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp != self.stamp:
            with open(self.path, encoding="utf-8") as f:
                self.value = json.load(f)
            self.stamp = stamp
        return self.value


# Both users sign in to the one principal /me/ (so discovery finds the same collections for
# the sync engine as for every app); the rights tell them apart by the login of the request,
# which the worker sets for the thread that serves it.
REQUEST = threading.local()


def make_auth(users_path):
    users = _Cached(users_path, {})

    class Auth(BaseAuth):
        def _login(self, login, password):
            u = users.get().get(login)
            if login in USERS and u and hmac.compare_digest(password_hash(u["salt"], password), u["hash"]):
                return PRINCIPAL
            return ""

    return Auth


def make_rights(meta_path):
    meta = _Cached(meta_path, {})

    class Rights(BaseRights):
        def authorization(self, user, path):
            if user != PRINCIPAL:
                return ""
            login = getattr(REQUEST, "login", None)
            sane = pathutils.strip_path(path)
            if not sane:
                return "R"
            parts = sane.split("/")
            if parts[0] != PRINCIPAL:
                return ""
            if len(parts) == 1:
                return "RW"
            if len(parts) == 2:
                info = meta.get().get("collections", {}).get("/%s/%s/" % (PRINCIPAL, parts[1]), {})
                if login != "sync" and info.get("read_only"):
                    return "r"      # FR-012: read-only on its server, read-only here
                return "rw"
            return ""

    return Rights


def configuration(root, users_path, meta_path):
    conf = radicale.config.load()
    conf.update({
        "auth": {"type": make_auth(users_path), "delay": "0.5"},
        "rights": {"type": make_rights(meta_path)},
        "storage": {"filesystem_folder": root},
        "web": {"type": "none"},
        "logging": {"level": os.environ.get("GLASSINE_PIM_STORE_LOG", "warning"), "mask_passwords": "True"},
    }, "glassine-pim", privileged=True)
    return conf
