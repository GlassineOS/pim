# SPDX-License-Identifier: GPL-2.0-or-later
"""Where a person's store, state and sockets live, and the few timings tests shorten."""

import json
import os
import tempfile

NAME = "glassine-pim"


def _xdg(var, default):
    return os.path.join(os.environ.get(var) or os.path.expanduser(default), NAME)


def data_dir():
    """The person's calendars and contacts: the store's items, replaced versions."""
    return _xdg("XDG_DATA_HOME", "~/.local/share")


def state_dir():
    """The account list, collection metadata, waiting changes, sync status databases."""
    return _xdg("XDG_STATE_HOME", "~/.local/state")


def runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR") or os.path.join(tempfile.gettempdir(), "%s-%d" % (NAME, os.getuid()))
    return os.path.join(base, NAME)


def store_root():
    return os.path.join(data_dir(), "store")


def ensure(path, mode=0o700):
    os.makedirs(path, mode=mode, exist_ok=True)
    os.chmod(path, mode)
    return path


def seconds(name, default):
    """A timing in seconds; GLASSINE_PIM_<NAME> overrides it (the host tests shorten them)."""
    v = os.environ.get("GLASSINE_PIM_" + name)
    return float(v) if v else default


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, value, mode=0o600):
    """Atomically, durably (FR-007, FR-042)."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        dfd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
