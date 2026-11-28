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
	# DNS for the discovery test: example.org answered here only (SRV + TXT of RFC 6764), nothing
	# else resolved, so no test asks a name server outside
	dnsmasq --no-resolv --no-hosts --local=/example.org/ --listen-address=127.0.0.1 --bind-interfaces \
		--srv-host=_caldavs._tcp.example.org,localhost,45443 --txt-record=_caldavs._tcp.example.org,path=/ \
		--host-record=localhost,127.0.0.1
	echo "nameserver 127.0.0.1" > /etc/resolv.conf
	export GLASSINE_PIM_TEST_DNS=1
	adduser -D -u 1000 tester
	cp -r /src /work
	chown -R tester /work /out
	exec su tester -c "cd /work && GLASSINE_PIM_TEST_DNS=1 sh test/session.sh $*"
' sh "$@"
