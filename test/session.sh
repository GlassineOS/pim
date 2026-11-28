#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
# A person's session for the tests: a private session bus with an unlocked secret storage
# (gnome-keyring, the provider GlassineOS packages), then pytest.
set -eu
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-$(mktemp -d)}
chmod 700 "$XDG_RUNTIME_DIR"
exec dbus-run-session -- sh -euc '
	eval "$(printf test-login | gnome-keyring-daemon --unlock --components=secrets)"
	export GNOME_KEYRING_CONTROL
	exec python3 -m pytest -q -p no:cacheprovider test "$@"
' sh "$@"
