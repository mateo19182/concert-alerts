# concert-alerts

Get a message when an artist in your music library announces a concert in your country.

It reads your artists (a [Navidrome](https://www.navidrome.org/) database or a plain text list),
checks Ticketmaster, Resident Advisor, DICE, Xceed, Livesic and the A Coruña city agenda, and sends a
digest of new and changed dates
through any command you choose (by default `tg send --html`, a small Telegram sender
to Telegram). It runs once, so schedule it daily with systemd or cron.

```
Concerts · 1/1 · 2 new dates
Next 365 days · ★ preferred areas · local times

Four Tet · 2 dates
• 27 Nov 2026 · ★ Barcelona · Razzmatazz · 23:00 · Event / tickets
• 29 Nov 2026 · Valencia · Sala X · 22:00 · Event / tickets

Source: Resident Advisor, Ticketmaster
```

## Install

Python 3.11+.

```sh
uv tool install git+https://github.com/mateo19182/concert-alerts
# or: pipx install git+https://github.com/mateo19182/concert-alerts
```

## Configure

```sh
install -d -m 700 ~/.config/concert-alerts
install -m 600 examples/config.example.json ~/.config/concert-alerts/config.json
```

The configuration must be mode 600 because it holds your Ticketmaster key. Relative paths are
resolved from its directory. Use `--config PATH` or `CONCERT_ALERTS_CONFIG` to put it elsewhere.

| Key | Default | Meaning |
| --- | --- | --- |
| `navidrome_db` | | Navidrome's `navidrome.db`, opened read-only. |
| `artists_file` | | Instead of Navidrome: one artist per line, optionally `name<TAB>MusicBrainz ID`; `#` lines are comments. |
| `ticketmaster_api_key` | | Consumer Key of a free [Ticketmaster developer](https://developer.ticketmaster.com/) app. |
| `country` | `ES` | ISO 3166 code; only venues confirmed in this country are kept. |
| `timezone` | `Europe/Madrid` | Used when a DICE start time has no offset. |
| `preferred_areas` | `[]` | Areas marked ★ and always shown. See below. |
| `max_nationwide_dates` | `3` | Artists with more upcoming dates than this are only shown in preferred areas. `0` shows everything. |
| `lookahead_days` | `365` | Search window, 1–730. |
| `ra_enabled` | `false` | Add Resident Advisor. |
| `dice_enabled`, `dice_notify` | `false` | Add DICE to the report; `dice_notify` also sends its dates. |
| `dice_places` | Spanish cities | City slugs that select DICE event URLs, required outside Spain. |
| `dice_page_budget` | `150` | DICE event pages fetched per run. |
| `xceed_enabled` | `false` | Add Xceed (club nights and festivals). |
| `livesic_enabled` | `false` | Add Livesic (Spain only). |
| `coruna_enabled` | `false` | Add the A Coruña city council's concert agenda (Spain only). |
| `artist_overrides` | `{}` | Provider artist ID → library artist ID, for ambiguous names, or `null` for a namesake that is not your artist. |
| `notify_command` | `["tg", "send", "-q", "--html"]` | Run with the message appended as the last argument. Exit 0 means delivered. |
| `user_agent` | `concert-alerts/<version>` | Sent to RA and DICE. |
| `state_db`, `report` | `state/events.db`, `state/latest.json` | Delivery history with every listing seen, and the last report. |

A preferred area matches on any of its city names, state/province names, state codes
(Ticketmaster's, without the country prefix) or postcode prefixes. The first matching area
labels the event. [`examples/preferred-areas.spain.json`](examples/preferred-areas.spain.json)
covers Galicia, Madrid and Barcelona:

```json
"preferred_areas": [
  {"label": "Madrid", "cities": ["Madrid"], "states": ["Comunidad de Madrid"],
   "state_codes": ["M", "MD"], "postcodes": ["28"]}
]
```

Messages are Telegram HTML (`<b>`, `<a>`), at most about 3,800 characters each. Any notifier that
accepts that works, for example a short script calling the Telegram Bot API.

## Run

```sh
concert-alerts library        # check the artist list
concert-alerts sync           # dry run: writes the report, sends nothing
concert-alerts sync --send    # send pending dates and mark them delivered
```

Review `state/latest.json` before the first `--send`: `events` are the matches,
`unresolved_artists` are provider names that matched nothing or more than one artist, and
`sources` shows each provider's status. A dry run never consumes pending dates.

Every listing from every source is kept in the `listings` table of `state_db`, matched or not,
with the date it was first and last seen; listings of one show share a `show_id`. Query it for
"what's on in city X on date Y":

```sh
sqlite3 -readonly state/events.db \
  "SELECT date, city, name, source FROM listings WHERE date='2027-03-19' AND city LIKE '%Coruña%'"
```

[`deploy/`](deploy) has systemd user units for a daily run at 18:00 and a failure alert.
Copy them to `~/.config/systemd/user/`, adjust the paths and the alert command, then
`systemctl --user enable --now concert-alerts.timer`.

## How it decides what to send

- **Matching.** MusicBrainz IDs when the provider gives them, otherwise exact names after Unicode
  and case normalisation. No fuzzy matching, no splitting of "A, B" credits, no guessing from event
  titles, except for the A Coruña agenda, which names no performers: there a library artist's full
  name (five characters or more, not shared by two artists) must appear in the title. Ambiguous
  names need an `artist_overrides` entry (`ra:<id>`, `dice:<slug>`, `xceed:<id>`, `livesic:<slug>`,
  `coruna:<name>` or the Ticketmaster attraction ID); map a namesake to `null` to ignore it.
- **Updates.** A date is sent again only if its date, time, venue, matched lineup or status
  (cancelled, postponed, rescheduled) changes. Going on sale, title or URL changes are not updates,
  nor is a lineup that shrinks because a source was missing. A listing that disappears is never
  reported as cancelled.
- **Duplicates.** Listings from two sources are one show when they share the local date and city
  (or venue, where a source only names a region), their known start times are at most an hour apart,
  and they share a performer; without a shared performer, the venue must match (ignoring words such
  as "Sala" and the city) and the titles must be alike or one must name the other's performer. Such a
  show is alerted once, under the first source that delivered it. Two shows by one artist at
  different known times stay separate.
- **Long tours.** Artists with many dates are limited to preferred areas; hidden dates stay pending,
  and each group says how many other dates were hidden.
- **Failures.** A source that fails is reported in the run and, when sending, in an extra
  "check incomplete" message; the others still run. If all fail, nothing is sent and the command
  exits non-zero. Every run writes `run-status.json` beside the report. Delivery is at least once.

## Sources

- **Ticketmaster** [Discovery API](https://developer.ticketmaster.com/products-and-docs/apis/discovery-api/v2/):
  throttled to its 5 requests/second and bounded per run; large windows are split to stay under
  its 1,000-result paging limit.
- **Resident Advisor**: RA's unofficial GraphQL endpoint, using the query approach of
  [Cuepoint](https://github.com/danilenzo/cuepoint) (MIT, see `THIRD_PARTY_NOTICES`). Covers every
  RA area in the country. Only linked RA artists are matched. Results are cached for six hours.
- **DICE**: DICE's public sitemaps and the schema.org data on each event page, two seconds between
  requests, only new or changed pages. DICE has no public listings API; the author uses it with
  DICE's permission, so ask DICE before enabling it. Fill the cache once outside the timer with
  `concert-alerts dice-cache --pages 1500`.
- **Xceed** [Open Event API](https://docs.xceed.me): open, no key. Every Xceed city in the country,
  cached for six hours. Lineups are often missing; those nights are saved but match no artist.
- **Livesic** [open data](https://livesic.com/datos-abiertos) (CC BY 4.0, "Datos: Livesic"): Spain's
  live music agenda, one performer per listing, cached for six hours. It relays other sites, so many
  of its listings merge into shows from the sources above.
- **A Coruña agenda**: the iCal feed behind the Concello da Coruña culture calendar (Concertos). It
  names no performers, so artists are matched by name in the title (see Matching). Check the
  council's terms before reusing its data beyond private alerts.

### Possible later sources

Checked in December 2026; none is wired in yet.

| Source | Coverage | How | Blocker |
| --- | --- | --- | --- |
| [Agenda de Cultura de Galicia](https://datos.gob.es/es/catalogo/a12002994-agenda-de-cultura-de-galicia1) | Galicia | Xunta open data | Livesic already relays part of it |
| [Kulturklik](https://opendata.euskadi.eus) and other regional/city open-data agendas (Madrid, Catalunya, Zaragoza, Castilla y León) | Their region | Open data, usually CC BY | One reader each; Livesic relays some |
| [Fever](https://developer.feverup.com) | Spain, Europe | Official API (MCP) | Machine credentials by email to data-ai@feverup.com |
| Entradas.com (Eventim), El Corte Inglés | Spain | Affiliate product feeds (AWIN) | Affiliate sign-up |
| Wegow | Spain | Undocumented public API | Unofficial, may break |
| Ataquilla | Galicia | Website only | Cloudflare bot challenge; Livesic relays some |
| Shotgun | Club nights | Organiser API only | No public search |
| Bandsintown | Worldwide, per artist | Artist API | Partners only, one key per artist |
| Songkick | Worldwide | API | No new keys; licences from $500/month |
| Eventbrite | Worldwide | API | Event search closed in 2019 |

Coverage is never complete: other ticket sites (Ataquilla, for one, blocks automated access),
unlinked artists and undated announcements are missed. No result means unknown, not "no concerts".

## Development

```sh
uv sync --group dev
uv run pytest -q
```

Tests use fixture libraries, mocked HTTP and fake notifiers; they make no network calls.
