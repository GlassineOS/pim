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

**Not started.** The first spec is
[`specs/001-calendar-and-contacts`](specs/001-calendar-and-contacts/spec.md). Settings'
accounts page is GlassineOS/shell spec 014.

GlassineOS is a hobby project, written largely with AI coding agents and not reviewed by
experts. Only what a change says was checked on hardware has been.

## License

GPL-2.0-or-later (`LICENSE`).
