#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-or-later
# The host tests in a clean Alpine container (what CI runs):
#   test/container.sh [pytest arguments]
# Needs docker or podman. The repository is mounted read-only; results go to out/.
set -eu
cd "$(dirname "$0")/.."
RUNTIME=${CONTAINER:-$(command -v docker || command -v podman)}
mkdir -p out
exec "$RUNTIME" run --rm -v "$PWD":/src:ro -v "$PWD/out":/out -w /src alpine:3.24 sh -euc '
	apk add -q $(cat test/apk-deps) >/dev/null
	adduser -D -u 1000 tester
	cp -r /src /work
	chown -R tester /work /out
	exec su tester -c "cd /work && sh test/session.sh $*"
' sh "$@"
