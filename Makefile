# SPDX-License-Identifier: GPL-2.0-or-later
PREFIX ?= /usr
BINDIR ?= $(PREFIX)/bin
LIBDIR ?= $(PREFIX)/lib/glassine-pim
DATADIR ?= $(PREFIX)/share
DESTDIR ?=
PYTHON ?= python3
# the Settings program (GlassineOS/shell), the only client that changes accounts
SETTINGS ?= $(BINDIR)/glassine-settings

.PHONY: all check check-container install

all:
	$(PYTHON) -m compileall -q src

# the host tests, on a host that has test/apk-deps (or their equivalents)
check:
	sh test/session.sh

# the same in a clean Alpine container (what CI runs)
check-container:
	sh test/container.sh

install:
	install -d $(DESTDIR)$(LIBDIR) $(DESTDIR)$(BINDIR) $(DESTDIR)$(DATADIR)/dbus-1/services \
		$(DESTDIR)$(DATADIR)/dbus-1/interfaces
	cp -r src/glassine_pim $(DESTDIR)$(LIBDIR)/
	find $(DESTDIR)$(LIBDIR) -name __pycache__ -prune -exec rm -rf {} +
	sed -i 's|@SETTINGS@|$(SETTINGS)|' $(DESTDIR)$(LIBDIR)/glassine_pim/caller.py
	install -Dm644 data/org.glassine.Pim1.xml $(DESTDIR)$(LIBDIR)/glassine_pim/data/org.glassine.Pim1.xml
	install -m644 data/org.glassine.Pim1.xml $(DESTDIR)$(DATADIR)/dbus-1/interfaces/
	sed 's|@LIBDIR@|$(LIBDIR)|' bin/glassine-pim > $(DESTDIR)$(BINDIR)/glassine-pim
	chmod 755 $(DESTDIR)$(BINDIR)/glassine-pim
	sed 's|@BINDIR@|$(BINDIR)|' data/org.glassine.Pim1.service.in > $(DESTDIR)$(DATADIR)/dbus-1/services/org.glassine.Pim1.service
