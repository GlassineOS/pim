# GlassineOS/pim

The person's calendars, to-dos, notes and contacts on GlassineOS, as GlassineOS/docs
decision 0017 describes:

- one store for each person, on the device, that every app is a client of;
- one account list for each person, set up in Settings, and the account service that adds
  outside calendar and contacts servers (Nextcloud, any CalDAV and CardDAV server);
- one sync engine, the only program that syncs the store with those servers.

The store's server and the sync engine are existing programs, packaged by
`GlassineOS/packages`; this repository holds what joins them and says what they must do
together. Account secrets go to the person's secret storage (GlassineOS/docs decision 0018),
which the packaging provides with gnome-keyring's secrets component.

The first spec is
[`specs/001-calendar-and-contacts`](specs/001-calendar-and-contacts/spec.md). Settings'
accounts page is GlassineOS/shell spec 014. Built so far: the store and its EDS sources.

## How it is built

| Program | Does |
|---|---|
| `glassine-pim` | the account service, one per person's session, on the session bus as `org.glassine.Pim1` (D-Bus activatable). It holds the store's socket and starts the store when the first client connects. |
| `glassine-pim-store` (`python3 -m glassine_pim.store.worker`) | the store: [Radicale](https://radicale.org) embedded, listening on `127.0.0.1` only, ending itself after 5 minutes without a client |

The store keeps the text a client uploaded, byte for byte: Radicale's own serializer would
change or refuse some app-only (`X-`) properties (`test/test_store.py` shows which).

Where things are, per person: the items in `$XDG_DATA_HOME/glassine-pim/store/`, the
collection list and defaults in `$XDG_STATE_HOME/glassine-pim/`, the store's credentials in
the Secret Service (schema `org.glassine.Pim1.Store`, attribute `user`).

### Evolution Data Server

When EDS is installed, the account service keeps one EDS source per collection in
`$XDG_CONFIG_HOME/evolution/sources/glassine-pim-NAME.source` (a calendar source carries the
Calendar, Task List and Memo List parts its collection accepts), all pointing at the store on
`127.0.0.1`, with the store's password under EDS's own secret schema. EDS's default sources
(`org.gnome.Evolution.DefaultSources`) follow the store's defaults, so GNOME apps put new
entries where every other app does. When a client other than EDS changes a collection, the
account service asks EDS's running backend to refresh (it never starts EDS for that).
EDS's built-in "Personal" sources stay as they are; nothing points at them.

An `X-` value is TEXT unless the property says otherwise (RFC 5545 3.8.8.2): a bare `;` or
`,` in it is not valid, and EDS writes it escaped (`neaten=on\;autograph=off`) when it edits
the item. The value it means is the same; apps that want their lines byte for byte write
valid TEXT.

The session starts the account service with `glassine-pim` (so the store's port is
listening before the first client); anything that calls it on the bus starts it too.

## Interfaces

`data/org.glassine.Pim1.xml` is the interface description. Contract version **1, draft**
(the `Version` property); a breaking change makes it `org.glassine.Pim2`.

### Store access (`org.glassine.Pim1.Store`, for every client)

- `GetAccess() -> (url, user, password)`: the store, as a CalDAV and CardDAV server at
  `http://127.0.0.1:PORT/me/` (the person's principal; calendars and address books are its
  children), and the credentials of the person's clients. Ask again in each session; the
  port can change when another person's store took it.
- `ListCollections() -> aa{sv}`: each collection with `href`, `url`, `type` (`calendar` or
  `addressbook`), `name`, `kinds` (`event`, `todo`, `journal`, `contact`), `read_only`,
  `account` (empty for on this device), `on_this_device` (the two that always exist),
  `count`, and `color` when it has one.
- `GetDefaults() -> a{ss}`: for each kind (`event`, `todo`, `journal`, `contact`) the
  `href` new items go to.
- Signals: `Changed(collection, item, what)` for each change the store accepted (`what`:
  `put`, `delete`, `props`, `created`; a move is a `delete` and a `put`),
  `CollectionsChanged()`, `DefaultsChanged(defaults)`.

The on-this-device collections are `/me/calendar/` (events, to-dos, journal entries) and
`/me/contacts/`; they can be renamed, not removed. A read-only collection refuses writes and
says so in `current-user-privilege-set`.

## Tests

    make check-container    # the host tests in alpine:3.24 (docker or podman)
    make check              # the same on a host with test/apk-deps installed

GlassineOS is a hobby project, written largely with AI coding agents and not reviewed by
experts. Only what a change says was checked on hardware has been.

## License

GPL-2.0-or-later (`LICENSE`).
