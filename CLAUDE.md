# CLAUDE.md — GlassineOS/pim

The person's calendar and contacts backend (see `README.md`), from spec
`specs/001-calendar-and-contacts/`. Python 3 with GLib (Gio D-Bus, libsecret); the store's
server is Radicale and the sync engine pimsync, both from Alpine.

- Tests: `make check-container` (alpine:3.24, what CI runs). Every change runs them.
- The D-Bus contract is `data/org.glassine.Pim1.xml` plus README "Interfaces"; change both
  together, and a breaking change only with a new major version.

- **Multi-device:** no device names in generic code. What differs per device comes from
  per-device config.
- Specs: Spec Kit 1.1.0 with the org preset (`.specify/`, setup in
  `.glassine/org/SPECS.md`). A new feature starts with `specs/###-name/spec.md` before any
  plan or code; only `spec.md` is committed. The repository principles are the last
  section of `.specify/memory/constitution.md`.
- Commits carry an `Assisted-by:` or `Co-Authored-By:` trailer. Never add
  `Signed-off-by`. Run `.glassine/org/scripts/safety-scan.sh --staged` before committing.
- Organization guidance for coding agents, including the project knowledge search
  (run `git submodule update --init` if the import below is missing):

@.glassine/org/AGENTS.md
