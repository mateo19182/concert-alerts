import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from functools import lru_cache
from html import escape
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import quote, urlsplit

from .library import name_key
from .region import Region


def safe_url(value):
    parsed = urlsplit(value or "")
    return value if parsed.scheme == "https" and parsed.hostname and not parsed.username else ""


def select_events(raw_events, index, region=Region()):
    selected, unresolved, unknown_locations = {}, {}, []
    for raw in raw_events:
        venues = raw.get("_embedded", {}).get("venues", [])
        if not venues:
            unknown_locations.append(str(raw.get("id", "")))
            continue
        venue = venues[0]
        country = venue.get("country", {}).get("countryCode", "").upper()
        if country != region.country:
            if not country:
                unknown_locations.append(str(raw.get("id", "")))
            continue
        artists = {}
        attractions = raw.get("_embedded", {}).get("attractions", [])
        for attraction in attractions:
            artist, issue = index.match(attraction)
            if artist:
                artists[artist.id] = artist.name
            elif issue:
                unresolved[(issue["provider_id"], issue["name"])] = issue
        dates = raw.get("dates", {})
        start = dates.get("start", {})
        event = {
            "id": str(raw["id"]), "name": raw.get("name", "Untitled event"),
            "date": start.get("localDate", ""), "time": start.get("localTime", ""),
            "timezone": dates.get("timezone", ""),
            "date_unknown": bool(start.get("dateTBA") or start.get("dateTBD")),
            "time_unknown": bool(start.get("timeTBA") or start.get("noSpecificTime")),
            "status": dates.get("status", {}).get("code", "unknown"),
            "venue": venue.get("name", ""), "venue_id": str(venue.get("id", "")),
            "city": venue.get("city", {}).get("name", ""), "country": country,
            "highlight": region.highlight(venue.get("city", {}).get("name", ""),
                                          venue.get("state", {}).get("name", ""),
                                          venue.get("state", {}).get("stateCode", "")), "artists": dict(sorted(artists.items())),
            "performers": [a["name"] for a in attractions if a.get("name")],
            "url": safe_url(raw.get("url", "")), "source": "Ticketmaster",
            "lineup_complete": False,
        }
        # One provider ID groups every artist on that event, including festivals.
        selected[event["id"]] = event
    events = sorted(selected.values(), key=lambda e: (not bool(e["highlight"]), e["date"], e["name"], e["id"]))
    return events, list(unresolved.values()), unknown_locations


def fingerprint(event):
    return hashlib.sha256(json.dumps(event, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@lru_cache(maxsize=None)
def place_key(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in value if not unicodedata.combining(c))))


# Bilingual and short forms of the same city, after place_key and a leading article are dropped.
CITY_ALIASES = {
    "donostia": "san sebastian", "donostia san sebastian": "san sebastian", "san sebastian donostia": "san sebastian",
    "vitoria gasteiz": "vitoria", "gasteiz": "vitoria", "pamplona iruna": "pamplona", "iruna": "pamplona",
    "alacant": "alicante", "castello": "castellon", "castello de la plana": "castellon",
    "castellon de la plana": "castellon", "orense": "ourense", "gerona": "girona", "lerida": "lleida",
    "palma de mallorca": "palma", "xixon": "gijon", "sangenjo": "sanxenxo", "bilbo": "bilbao",
}
VENUE_FILLER = {"sala", "club", "the", "la", "el", "les", "los", "las", "de", "del", "d", "l", "a", "o", "discoteca"}
UNKNOWN_VENUES = {"", "tba", "tbc", "venue tba", "secret location", "secret venue", "ubicacion secreta"}
TITLE_FILLER = {"en", "y", "e", "con", "and", "with", "presenta", "presents", "live", "concierto", "concerto",
                "concert", "tour", "gira", "xira", "de", "la", "el", "the", "a", "o"}
IGNORED_PERFORMERS = {"various artists", "varios artistas", "artistas varios", "tba", "tbc", "dj", "djs",
                      "residents", "resident djs", "invitados", "guests", "special guests"}


@lru_cache(maxsize=None)
def city_key(city):
    words = place_key(city).split()
    if len(words) > 1 and words[0] in {"a", "la", "el", "l", "o", "es"}:
        words = words[1:]
    return CITY_ALIASES.get(" ".join(words), " ".join(words))


@lru_cache(maxsize=None)
def venue_words(venue, city):
    key = place_key(venue)
    if key in UNKNOWN_VENUES or key.startswith(("tba ", "tbc ")):
        return frozenset()
    return frozenset(key.split()) - VENUE_FILLER - set(place_key(city).split())


def start_minutes(event):
    # RA and DICE file a show with no announced start at 23:59.
    if event["time_unknown"] or not event["time"] or event["time"][:5] == "23:59":
        return None
    try:
        hours, minutes = event["time"][:5].split(":")
        return int(hours) * 60 + int(minutes)
    except ValueError:
        return None


def lineup_keys(event):
    return ({name_key(p) for p in event.get("performers", ())} - IGNORED_PERFORMERS) | {
        "library:" + artist for artist in event["artists"]}


def similar_titles(left, right):
    left, right = (set(place_key(t).split()) - TITLE_FILLER for t in (left, right))
    if not left or not right:
        return False
    shorter = min(left, right, key=len)
    # "Mojo Workin' 2027" is the same show as "Mojo Workin' 2027: Natty Bo".
    return len(left & right) / len(left | right) >= 0.5 or (len(shorter) >= 2 and shorter <= left & right)


def named_in_title(event, other):
    """One of event's performers is named in other's title (a feed without a lineup)."""
    title = f" {place_key(other['name'])} "
    return any(len(key) >= 4 and f" {key} " in title for key in map(place_key, event.get("performers", ())))


def same_show(left, right):
    """Two sources' listings of one show: same day, same city or venue, compatible start, and a
    shared performer, or else the same venue and a similar title or a performer named in the title."""
    if (left["source"] == right["source"] or left["date_unknown"] or right["date_unknown"]
            or left["date"] != right["date"]):
        return False
    times = start_minutes(left), start_minutes(right)
    # Known starts more than an hour apart are separate shows (early and late sets); doors vs start is not.
    if None not in times and abs(times[0] - times[1]) > 60:
        return False
    venues = venue_words(left["venue"], left["city"]), venue_words(right["venue"], right["city"])
    same_venue = all(venues) and (venues[0] <= venues[1] or venues[1] <= venues[0])
    shared = lineup_keys(left) & lineup_keys(right)
    cities = city_key(left["city"]), city_key(right["city"])
    if cities[0] != cities[1]:
        # RA files some venues under a region ("North (RA area)", "Mallorca"); then the venue or
        # the lineup must agree.
        words = [set(place_key(e["city"]).split()) for e in (left, right)]
        broader = (any(not c or c.endswith("ra area") for c in cities)
                   or words[0] <= words[1] or words[1] <= words[0])
        if not broader or not (same_venue or shared):
            return False
    if shared:
        return True
    return same_venue and (similar_titles(left["name"], right["name"])
                           or named_in_title(left, right) or named_in_title(right, left))


def group_shows(events):
    """Source ID → ID of the first listing of the same show, in list order."""
    show, by_date = {}, defaultdict(list)
    for event in events:
        show[event["id"]] = event["id"]
        if not event["date_unknown"]:
            match = next((other for other in by_date[event["date"]] if same_show(event, other)), None)
            if match:
                show[event["id"]] = show[match["id"]]
            by_date[event["date"]].append(event)
    return show


def notification_signature(event):
    # Source attribution, title wording and URL changes alone do not warrant another alert.
    # Nor does a sale-window change (not on sale -> on sale): the date was already announced.
    status = "listed" if event["status"] in {"onsale", "listed", "offsale"} else event["status"]
    return (event["date"], event["time"][:5], event["date_unknown"], event["time_unknown"],
            place_key(event["venue"]), place_key(event["city"]), sorted(event["artists"]), status)


def match_lineup(index, performers, prefix):
    """Library artists among (provider ID, name) pairs, and the names that matched nothing."""
    artists, unresolved = {}, []
    for provider_id, name in performers:
        match, issue = index.match({"id": f"{prefix}:{provider_id or name}", "name": name})
        if match:
            artists[match.id] = match.name
        elif issue:
            unresolved.append(issue)
    return dict(sorted(artists.items())), unresolved


def listing(id, name, source, date, time, venue, city, region, artists, performers, url, status="listed",
            postcode="", state=""):
    return {
        "id": id, "name": name or "Untitled event", "date": date, "time": time,
        "date_unknown": not date, "time_unknown": not time, "timezone": region.timezone, "status": status,
        "venue": venue, "venue_id": "", "city": city, "country": region.country,
        "highlight": region.highlight(city, state, postcode=postcode), "artists": artists,
        "performers": performers, "url": safe_url(url), "source": source, "lineup_complete": False,
    }


def in_window(moment, start, end):
    return start is None or (moment >= start and (end is None or moment <= end))


def select_ra_events(raw_events, index, start=None, end=None, region=Region()):
    selected, unresolved, unknown_locations = [], [], []
    for raw in raw_events:
        start_time = raw.get("startTime")
        zone = (raw.get("area") or {}).get("ianaTimeZone")
        if start_time and zone and start is not None:
            try:
                actual_start = datetime.fromisoformat(start_time)
                if actual_start.tzinfo is None:
                    actual_start = actual_start.replace(tzinfo=ZoneInfo(zone))
                if not in_window(actual_start, start, end):
                    continue
            except (ValueError, ZoneInfoNotFoundError):
                unknown_locations.append("ra:" + str(raw["id"]))
                continue
        venue = raw.get("venue") or {}
        area = venue.get("area") or {}
        if (area.get("country") or {}).get("urlCode", "").upper() != region.country:
            unknown_locations.append("ra:" + str(raw["id"]))
            continue
        artists = {}
        for artist in raw.get("artists") or []:
            match, issue = index.match({"id": "ra:" + str(artist["id"]), "name": artist["name"]})
            if match:
                artists[match.id] = match.name
            elif issue:
                unresolved.append(issue)
        if not raw.get("artists"):
            unresolved.append({"provider_id": "ra:" + str(raw["id"]), "name": raw["title"], "reason": "no linked RA artists"})
        if artists and re.search(r"listening session|sesión de escucha|sessió d'escolta", name_key(raw["title"])):
            unresolved.append({"provider_id": "ra:" + str(raw["id"]), "name": raw["title"],
                               "reason": "listening session; artist performance unconfirmed"})
            artists = {}
        address = venue.get("address") or ""
        if not address and place_key(venue.get("name") or "") in {"", "tba", "tbc", "venue tba"}:
            unknown_locations.append("ra:" + str(raw["id"]))
            continue
        postal = re.search(r"\b(\d{5})\s+([^,;\n]+)", address)
        city = postal.group(2).strip() if postal else area.get("name", "")
        if not postal and city in {"North", "South", "East"}:
            city += " (RA area)"
        local_start = raw.get("startTime") or ""
        selected.append({
            "id": "ra:" + str(raw["id"]), "name": raw["title"],
            "date": (raw.get("date") or "")[:10], "time": local_start[11:19],
            "date_unknown": not bool(raw.get("date")), "time_unknown": not bool(local_start),
            "timezone": (raw.get("area") or {}).get("ianaTimeZone") or "",
            "status": "listed", "venue": venue.get("name") or "",
            "venue_id": "ra:" + str(venue.get("id", "")), "city": city, "country": region.country,
            "highlight": region.highlight(city, postcode=postal.group(1) if postal else ""),
            "artists": dict(sorted(artists.items())),
            "performers": [a["name"] for a in raw.get("artists") or [] if a.get("name")],
            "url": safe_url("https://ra.co/events/" + str(raw["id"])),
            "source": "Resident Advisor", "lineup_complete": False,
        })
    return selected, unresolved, unknown_locations


def select_dice_events(raw_events, index, start=None, end=None, region=Region()):
    selected, unresolved, unknown_locations = [], [], []
    for raw in raw_events:
        id = "dice:" + raw["url"].rstrip("/").rsplit("/", 1)[-1].split("-", 1)[0]
        try:
            actual_start = datetime.fromisoformat(raw["start"])
            if actual_start.tzinfo is None:
                actual_start = actual_start.replace(tzinfo=ZoneInfo(region.timezone))
        except (ValueError, TypeError):
            unknown_locations.append(id)
            continue
        if not in_window(actual_start, start, end):
            continue
        if raw.get("country") != region.country:
            if not raw.get("country"):
                unknown_locations.append(id)
            continue
        performers = raw.get("artists") or []
        artists, issues = match_lineup(index, [(a.get("id"), a["name"]) for a in performers], "dice")
        unresolved.extend(issues)
        postal = re.search(r"\b(\d{5})\b", raw.get("postal") or raw.get("address") or "")
        postcode = postal.group(1) if postal else (raw.get("postal") or "")
        city = raw.get("locality") or ""
        # startDate is the venue's wall-clock time with its offset.
        selected.append({
            "id": id, "name": raw["name"], "date": raw["start"][:10], "time": raw["start"][11:19], "date_unknown": False, "time_unknown": not raw["start"][11:19],
            "timezone": region.timezone, "status": raw.get("status") or "listed",
            "venue": raw.get("venue") or "", "venue_id": "", "city": city, "country": region.country,
            "highlight": region.highlight(city, postcode=postcode),
            "artists": artists, "performers": [a["name"] for a in performers],
            "url": safe_url(raw["url"]), "source": "DICE", "lineup_complete": False,
        })
    return selected, unresolved, unknown_locations


def select_livesic_events(raw_events, index, start=None, end=None, region=Region()):
    selected, unresolved, unknown_locations = [], [], []
    for raw in raw_events:
        id = "livesic:" + raw["id"]
        try:
            actual_start = datetime.fromisoformat(raw["fecha_inicio"])
        except ValueError:
            unknown_locations.append(id)
            continue
        venue = raw.get("sala") or {}
        if region.country != "ES" or place_key(venue.get("pais") or "") not in {"espana", "spain"}:
            continue
        if not in_window(actual_start, start, end):
            continue
        artist = raw.get("artista") or {}
        performers = [(artist.get("slug"), artist["nombre"])] if artist.get("nombre") else []
        artists, issues = match_lineup(index, performers, "livesic")
        unresolved.extend(issues)
        selected.append(listing(
            id, raw["titulo"], "Livesic", raw["fecha_inicio"][:10], raw["fecha_inicio"][11:19],
            venue.get("nombre") or "", venue.get("municipio") or "", region, artists,
            [name for _, name in performers], raw.get("entradas_url") or raw.get("url") or "",
            postcode=venue.get("codigo_postal") or "", state=venue.get("provincia") or ""))
    return selected, unresolved, unknown_locations


def select_xceed_events(raw_events, index, start=None, end=None, region=Region()):
    selected, unresolved, unknown_locations = [], [], []
    for raw in raw_events:
        id = "xceed:" + raw["id"]
        city = raw["venue"]["city"]
        if city["country"].upper() != region.country:
            continue
        try:
            moment = datetime.fromtimestamp(raw["startingTime"], timezone.utc)
            local = moment.astimezone(ZoneInfo(city["timezone"] or region.timezone))
        except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
            unknown_locations.append(id)
            continue
        if not in_window(moment, start, end):
            continue
        artists, issues = match_lineup(index, [(a["id"], a["name"]) for a in raw["lineup"]], "xceed")
        unresolved.extend(issues)
        postal = re.search(r"\b(\d{5})\b", raw["venue"]["address"])
        url = f"https://xceed.me/en/{city['slug']}/event/{raw['slug']}/{raw['legacyId']}" if raw.get("legacyId") else ""
        selected.append(listing(
            id, raw["name"], "Xceed", local.date().isoformat(), local.strftime("%H:%M:%S"),
            "" if raw["venueIsSecret"] else raw["venue"]["name"], city["name"], region, artists,
            [a["name"] for a in raw["lineup"]], url, postcode=postal.group(1) if postal else ""))
    return selected, unresolved, unknown_locations


def title_artists(index, title, prefix):
    """Library artists whose full name appears in a title, for feeds that name no performers."""
    text = f" {place_key(title)} "
    found = {}
    for name, ids in index.names.items():
        key = place_key(name)
        # Short names ("Dave") match too many titles; ambiguous ones match none.
        if len(key) >= 5 and len(ids) == 1 and f" {key} " in text:
            match, _ = index.match({"id": f"{prefix}:{key}", "name": name})
            if match:
                found[match.id] = match.name
    return dict(sorted(found.items()))


def select_coruna_events(raw_events, index, start=None, end=None, region=Region()):
    selected = []
    for raw in raw_events:
        artists = title_artists(index, raw["title"], "coruna")
        for day in raw["dates"]:
            moment = datetime.fromisoformat(f"{day}T{raw['time'] or '23:59:00'}").replace(
                tzinfo=ZoneInfo(region.timezone))
            if region.country != "ES" or not in_window(moment, start, end):
                continue
            id = "coruna:" + raw["uid"] + (f":{day}" if len(raw["dates"]) > 1 else "")
            selected.append(listing(
                id, raw["title"], "A Coruña agenda", day, raw["time"], raw["venue"] or raw["address"],
                raw["locality"], region, artists, list(artists.values()), raw["url"], status=raw["status"],
                postcode=raw["postal"]))
    return selected, [], []


def telegram_text(text, units=800):
    # Hermes interprets MEDIA: as a local attachment, even inside message text.
    text = re.sub(r"MEDIA:", "MEDIA∶", text, flags=re.IGNORECASE)
    return text.encode("utf-16-le")[:units * 2].decode("utf-16-le", errors="ignore")


def telegram_html(text, units=800):
    escaped, length = [], 0
    for character in telegram_text(text, units):
        entity = escape(character)
        size = len(entity.encode("utf-16-le")) // 2
        if length + size > units:
            break
        escaped.append(entity)
        length += size
    return "".join(escaped)


def notification(event, changed=False, show_title=False):
    when = "Date TBA" if event["date_unknown"] else (event["date"] or "Date unknown")
    if not event["date_unknown"] and event["date"]:
        try:
            when = date.fromisoformat(event["date"]).strftime("%d %b %Y")
        except ValueError:
            pass
    city = ("★ " if event["highlight"] else "") + telegram_html(event["city"], 120)
    parts = [telegram_html(when, 80), city, telegram_html(event["venue"], 200)]
    if event["time"] and not event["time_unknown"]:
        parts.append(telegram_html(event["time"][:5], 20))
    if changed:
        parts.append("Updated")
    if event["status"] not in {"onsale", "listed"}:
        status = {"offsale": "Not on sale", "cancelled": "CANCELLED",
                  "postponed": "POSTPONED", "rescheduled": "RESCHEDULED"}
        parts.append(status.get(event["status"], telegram_html(event["status"], 80)))
    text = "• " + " · ".join(part for part in parts if part)
    if show_title:
        text += "\n  " + telegram_html(event["name"], 200)
    url = safe_url(event["url"])
    # URL-encode Hermes' attachment marker without changing its decoded destination.
    url = re.sub(r"MEDIA:", "MEDIA%3A", url, flags=re.IGNORECASE)
    href = escape(quote(url, safe=":/?&=#%+@,;"), quote=True) if url else ""
    if href and len(href.encode("utf-16-le")) // 2 <= 1000:
        text += f' · <a href="{href}">Event / tickets</a>'
    return text
