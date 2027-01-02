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
accounts page is GlassineOS/shell spec 014. Built: the store, its EDS sources, the account service and the sync.

## How it is built

| Program | Does |
|---|---|
| `glassine-pim` | the account service, one per person's session, on the session bus as `org.glassine.Pim1` (D-Bus activatable). It holds the store's socket and starts the store when the first client connects. |
| `glassine-pim-store` (`python3 -m glassine_pim.store.worker`) | the store: [Radicale](https://radicale.org) embedded, listening on `127.0.0.1` only, ending itself after 5 minutes without a client |
| `/usr/libexec/glassine-pim/tools` | the calendar's tools for the assistant (see "Tools"), one run per call |
| `glassine-pim-sync` (`python3 -m glassine_pim.sync.engine`) | one sync run of one account: [pimsync](https://pimsync.whynothugo.nl) does the syncing; this program reaches the store and the server for it, resolves its conflicts and reports one result |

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

### Syncing

pimsync syncs each linked collection with its counterpart on the server (one pair each,
the store on one side). It reaches both sides through unix sockets the sync run serves
(pimsync's `socket` directive): the run adds the sign-in, does the TLS (the system's trust, or
the one certificate the person trusted for the account), and sees every answer. So the
secret is never in pimsync's configuration, and a refused sign-in, a changed certificate, a
server that can't be reached or isn't a calendar server (a captive portal), and each entry
the server refused, with why, become the account's status.

- **When:** a change made here goes out within a minute (20 s after the last change, at
  most 60 s after the first); the server's changes come in every 15 minutes, when the
  network comes up (NetworkManager), when the device wakes (the boot clock jumped against the
  monotonic one), on Sync now and on resume. Nothing wakes a sleeping device.
- **Waiting changes:** every change a client makes to a linked collection is written to a
  list in `$XDG_STATE_HOME/glassine-pim/waiting/` before anything is sent, so nothing waits
  only in memory; a change leaves the list after a run that sent it.
- **Conflicts:** an item changed here and on the server: the version changed later wins as a
  whole item (the times each side recorded, then the item's own `LAST-MODIFIED`, `DTSTAMP`
  or `REV`; a tie goes to this device). The other is kept for 30 days as a replaced version
  (`$XDG_DATA_HOME/glassine-pim/versions/`), which Settings can bring back. A changed
  collection property (a name, a colour) takes the server's. A version brought back
  while a sync of that account is running waits until the sync is over, then is written
  and goes out in the next one, so the running sync can't put the version it had read
  back over it. If that sync runs on, the restore's call is answered as accepted once it
  has waited a while, rather than being left open past its caller's timeout and reported
  failed while it still lands.
- **Emptied collections:** a collection emptied here empties the server's only when the
  waiting list shows the person deleted its entries; one emptied on the server is emptied
  here after its items were kept as replaced versions.
- **App data:** when the server gives back an item without the `X-` properties this device
  wrote, the store keeps the device's and the account says the server doesn't keep app data.
- **Removed and renamed on the server:** a removed collection stays here, unlinked, with a
  note; a renamed one is renamed here.

The person's secrets are in the Secret Service (schema `org.glassine.Pim1.Account`,
attribute `account`); the account list (`$XDG_STATE_HOME/glassine-pim/accounts.json`) holds
none.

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
- `SetDefault(kind, href)`: where new items of that kind go, for every client (an app's own
  setting, such as the planner's "New entries go to"); the collection must take the kind and
  be writable, else `org.glassine.Pim1.Error.Invalid`. `DefaultsChanged` tells every client.
- Signals: `Changed(collection, item, what)` for each change the store accepted (`what`:
  `put`, `delete`, `props`, `created`; a move is a `delete` and a `put`),
  `CollectionsChanged()`, `DefaultsChanged(defaults)`.

The on-this-device collections are `/me/calendar/` (events, to-dos, journal entries) and
`/me/contacts/`; they can be renamed, not removed. A read-only collection refuses writes and
says so in `current-user-privilege-set`.

### Accounts (`org.glassine.Pim1.Accounts`, Settings and every app)

Any app may read: `ListAccounts()`, `GetAccount(id)`, the signals `AccountsChanged()` and
`StatusChanged(id, status)` (at most every 5 seconds per account). An account has `id`,
`kind`, `name`, `server`, `host`, `user`, `paused`, `collections` (its local hrefs),
`remote_collections` and `status`. A status has `state` (`syncing`, `synced`, `waiting`,
`unreachable`, `sign-in`, `certificate`, `conflict`, `not-kept`, `paused`), `words` (the
line to show, such as "Synced 2 minutes ago"), `action` (what its button does), `waiting`,
`refused`, `conflicts`, `last_sync`, `notes`, and `progress_done`/`progress_total` during a
first sync.

Settings alone changes the list, an account or the defaults: `StartFlow(kind)`,
`Reconnect(id)` (sign in again, trust a new certificate), `Rename`, `SetPaused`, `SyncNow`,
`SetDefault(kind, href)`, `SetCollectionEnabled(id, remote, on, keep)`, `Remove(id, keep)`
(never touches the server), `RestoreReplaced` and `Import(path, href)`; from any other client
they fail with `org.glassine.Pim1.Error.NotAllowed` (see "Who may use accounts"). What
only Settings' pages read is Settings' alone too, and refused the same way:
`GetRemovalInfo(id)`, `ListReplaced(id)`, `ListRefused(id)`, `ListWaiting(id)` and
`InspectImport(path)`. An app shows how many changes wait and how many were refused from the
status (`waiting`, `refused`) and sends the person to Settings for the entries. Errors are
`org.glassine.Pim1.Error.NotFound`, `.Invalid`, `.WrongState`, `.NotAllowed` or `.Failed`,
with a message in plain words.

### Who may use accounts

Every client may read the account list and the status (`ListAccounts`, `GetAccount`,
`Version`, the signals) and use the store. Everything else on `org.glassine.Pim1.Accounts`,
the changes and the lists only Settings shows, answers Settings alone.

A client is Settings when its process runs the Settings program, `/usr/bin/glassine-settings`
(GlassineOS/shell; `make install SETTINGS=…` names another path): the account service asks
the bus for the caller's process (`GetConnectionUnixProcessID`) and looks at
`/proc/PID/exe`. That is the program itself, or, since Settings is a Python script, the
interpreter on its `#!` line with the script as the argument it was started with
(`/proc/PID/cmdline`). Files are compared by device and inode, with the caller's paths taken
inside its own root and working directory, so a copy, or a file of that name in a sandbox,
is not Settings. The answer is kept for each unique bus name (the bus never gives a name out
twice).

A flow (`org.glassine.Pim1.Flow`) answers only the unique bus name that started it, so no
other client can read what was typed or pass on a step; that one can't be pretended.

What the Settings check is, and isn't, on a session bus that is the person's alone:

- It keeps apps from changing accounts, or reading Settings' lists, by mistake or because
  they want to: an app that is not Settings is refused, and an app in a Flatpak sandbox reaches the bus through
  `xdg-dbus-proxy`, so its process is the proxy's and it is refused too.
- It is not a wall against a program that wants in. Every program of the person runs as the
  same user: one can start the real Settings with code of its own (`PYTHONPATH`, a
  `sitecustomize`, `LD_PRELOAD`, a debugger), or change `accounts.json` and the secret
  storage itself. The bus policy can't do better: on a session bus it tells users apart, not
  programs.
- Settings left running across an update of Python is refused until it starts again: the
  interpreter it runs is no longer the installed file.
- The process the bus names is the one that connected; if it ended and its number went to
  another process before the first call was checked, that process is the one looked at.
- `GLASSINE_PIM_SETTINGS` (programs, split by `:`), in the account service's environment,
  names other Settings programs; the host tests use it. Whoever starts the account service
  chooses its environment.

### The connection flow (`org.glassine.Pim1.Flow`)

`StartFlow` returns an object for one run of the flow. `GetState()` and `StateChanged(state)`
give its state; Settings shows it and passes on what the person did (`SubmitAddress`,
`AcceptHost`, `TrustCertificate`, `SubmitPassword`, `Choose`, `Confirm`, `Back`, `Cancel`).
The states are `address`, `finding`, `confirm-host`, `certificate`, `browser` (Nextcloud's
sign-in for apps: the account service opens it in the web browser; the state carries the
link for a code to scan), `password`, `choose`, `leaves` (what leaves the device, with the
number of entries it would copy), `adding`, and the ends `done`, `exists`, `cancelled`,
`failed`, `timed-out`. The state echoes what was typed (`address`, `user`) for Back; it never
echoes a password. Leaving before `done`, or closing Settings, leaves nothing behind, and an
app password Nextcloud granted is given back. The interface description lists each state's
fields.

## Tools

The calendar offers two tools to the assistant (tool contract version 1 of
GlassineOS/assistant, `docs/tools.md`): `make install` puts the declaration
`org.glassine.Calendar.json` in `/usr/share/glassine/tools/` and the program it names in
`/usr/libexec/glassine-pim/tools`. The program reads one request on stdin, writes one answer
and ends. It is a client of the store like any app (`GetAccess`, `ListCollections`,
`GetDefaults`, then CalDAV).

- `list_events(when)`: the events and the open to-dos due in a day or period, in every
  calendar, sorted, at most 20 lines and then how many more. "Next appointment" gives the next
  event. The store picks the objects by time range; repeats, exceptions and time zones are
  worked out by the program (`agenda.py`), since the store's own `expand` fails on floating
  repeats and leaves out added dates.
- `add_event(title, when)`: `prepare` works out the day and time and gives the sentence the
  person is asked; `run` takes only those resolved values and writes one event to the default
  event calendar. One hour unless said otherwise, a whole day when only a day is said. No
  repeating events, and nothing in the past.

**Draft, nothing calls it yet:** a linked person can propose an event (GlassineOS/circles,
`specs/003-proposals`; the calls are in "Proposals from another person" of the tool contract).

- `plan` takes exact days or moments and interprets no words. It gives the sentence the person is
  asked, and a plan with the title, the time in UTC, and the calendar. In the sentence the title
  comes last, so nothing in it can pass for the time.
- `do` writes exactly this plan, once. The event's id comes from the mark, and the event keeps a
  short hash of the plan (`X-GLASSINE-PLAN`), so a repeated call finds it even if the person has changed
  it since. If they have deleted it in between, a repeated call adds it again.
- If the calendar is gone or read-only, the answer is `stale`. If it isn't known whether the event was
  written, the program ends with status 1 and no answer, and the caller asks again.
- An event from someone else has `X-GLASSINE-PROPOSED:TRUE`. Nothing reads it yet. Both properties go to
  the server if the calendar is a synced one.

The person reads the device's language (German, else English): the declaration's `name[de]` and its
like, and `prepare`'s sentence (`ASKED` in `tools.py`). The model is told everything in English.

Days and times are read in German and English (`when.py`, a pure function of the text and the
current moment) from the person's own words, and from the model's `when` only if those name no
day or time; a clock time alone gets its day from the model's `when`, which may know it from
earlier in the conversation. A part of the day without a clock time ("tonight") is asked about.
A bare hour is the reading between 08:00 and 20:00 ("um 3" is 15:00, "halb
acht" 19:30). A weekday is its next occurrence; a date without a year is the next one (asked
about, one in the last month is this year's). What can't be told is refused with a sentence.

## Tests

    make check-container    # the host tests in alpine:3.24 (docker or podman)
    make check              # the same on a host with test/apk-deps installed

GlassineOS is a hobby project, written largely with AI coding agents and not reviewed by
experts. Only what a change says was checked on hardware has been.

## License

GPL-2.0-or-later (`LICENSE`).
