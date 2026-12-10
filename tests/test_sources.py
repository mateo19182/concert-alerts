import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from concert_alerts.__main__ import sync
from concert_alerts.coruna import Coruna, parse_feed
from concert_alerts.events import (group_shows, same_show, select_coruna_events, select_livesic_events,
                                   select_xceed_events)
from concert_alerts.library import Artist, ArtistIndex
from concert_alerts.livesic import Livesic, compact
from concert_alerts.state import State
from concert_alerts.ticketmaster import ProviderError
from concert_alerts.xceed import Xceed

START = datetime(2026, 12, 10, tzinfo=timezone.utc)
END = START + timedelta(days=365)


def show(source, venue, time="21:00:00", city="Barcelona", performers=("Four Tet",), artists=None, **fields):
    return {"id": f"{source}:{venue}:{time}", "name": fields.pop("name", "Four Tet"), "date": "2027-03-19",
            "time": time, "date_unknown": False, "time_unknown": not time, "timezone": "Europe/Madrid",
            "status": "listed", "venue": venue, "venue_id": "", "city": city, "country": "ES", "highlight": "",
            "artists": {"four": "Four Tet"} if artists is None else artists, "performers": list(performers),
            "url": "", "source": source, "lineup_complete": False, **fields}


@pytest.mark.parametrize("left,right", [
    # Real pairs from the delivery history that used to alert twice.
    (show("RA", "The Bassement", "23:00:00", "Madrid"), show("DICE", "The Bassement Club", "23:00:00", "Madrid")),
    (show("RA", "Seaseaclub Barcelona", "17:00:00"), show("DICE", "SEASEACLUB", "17:00:00")),
    (show("RA", "Nitsa Club", "23:59:00"), show("DICE", "SALA APOLO", "23:59:00")),
    (show("RA", "Fira Barcelona", "17:00:00"), show("DICE", "Fira Montjuïc (MIRA Festival)", "17:30:00")),
    (show("TM", "Sala Pelícano", city="La Coruña"), show("Livesic", "Pelícano", "", city="A Coruña")),
    (show("TM", "Kafe Antzokia", city="Bilbao"), show("Livesic", "Kafe Antzokia", city="North (RA area)")),
    (show("RA", "TBA - Otherways Site", "14:00:00", city="Mallorca", name="Otherways Festival"),
     show("Xceed", "Es Jardí Mallorca", "14:00:00", city="Palma de Mallorca", name="Otherways Festival")),
    # No lineup on one side: same venue and a similar title.
    (show("RA", "Razzmatazz", performers=(), artists={}, name="Four Tet live"),
     show("Xceed", "Sala Razzmatazz", "", performers=(), artists={}, name="FOUR TET (live)")),
    (show("DICE", "Dabadaba", performers=(), artists={}, name="Mojo Workin' 2027"),
     show("Livesic", "Dabadaba", "21:30:00", performers=("Natty Bo",), artists={}, name="Mojo Workin' 2027: Natty Bo")),
    (show("Livesic", "Coliseum", performers=("Abraham Cupeiro",), artists={}, name="Mythos"),
     show("A Coruña agenda", "Coliseum", performers=(), artists={}, name="ABRAHAM CUPEIRO & ORQUESTRA SINFÓNICA")),
])
def test_same_show_across_sources(left, right):
    assert same_show(left, right) and same_show(right, left)


@pytest.mark.parametrize("left,right", [
    (show("RA", "Apolo", "19:00:00"), show("DICE", "Apolo", "23:00:00")),  # early and late shows
    (show("RA", "Apolo"), show("RA", "Apolo (2)")),  # one source's own listings stay apart
    (show("RA", "Apolo"), show("DICE", "Apolo", city="Madrid")),
    (show("RA", "Apolo", city="Madrid"), show("DICE", "La Riviera", city="Humanes de Madrid", performers=(),
                                                artists={}, name="Four Tet")),
    (show("RA", "Apolo"), {**show("DICE", "Apolo"), "date": "2027-03-20"}),
    (show("RA", "Apolo", performers=(), artists={}, name="Techno night"),
     show("DICE", "Apolo", performers=(), artists={}, name="Jazz jam")),
    (show("RA", "Apolo", performers=("Various Artists",), artists={}, name="A"),
     show("DICE", "Razzmatazz", performers=("Various Artists",), artists={}, name="B")),
])
def test_different_shows_stay_apart(left, right):
    assert not same_show(left, right)


def test_every_listing_is_saved_and_grouped_into_shows(tmp_path):
    listings = [show("RA", "The Bassement"), show("DICE", "The Bassement Club"),
                show("Xceed", "Razzmatazz", performers=("Someone else",), artists={}, name="Other")]
    assert group_shows(listings) == {listings[0]["id"]: listings[0]["id"], listings[1]["id"]: listings[0]["id"],
                                     listings[2]["id"]: listings[2]["id"]}
    state = State(tmp_path / "events.db")
    assert state.save_listings(listings) == 2
    assert state.save_listings(listings[:1]) == 1  # a later run only refreshes what it saw
    rows = state.db.execute("SELECT id, show_id, source FROM listings ORDER BY source").fetchall()
    assert len(rows) == 3 and rows[0][1] == listings[0]["id"] and rows[2][2] == "Xceed"
    state.close()


def test_two_delivered_listings_merge_without_another_alert(tmp_path):
    ra, dice = show("RA", "Nitsa Club", "23:59:00"), show("DICE", "SALA APOLO", "23:59:00")
    state = State(tmp_path / "events.db")
    state.delivered(state.observe([ra]))
    state.delivered(state.observe([dice]))  # delivered apart under the old rule
    merged, duplicates = state.reconcile([ra, dice, show("Livesic", "Sala Apolo", "")])
    assert [e["id"] for e in merged] == [ra["id"]] and len(duplicates) == 2
    assert state.observe(merged) == []
    state.close()


def test_a_shrinking_lineup_is_not_an_update(tmp_path):
    both = show("TM", "Apolo", artists={"four": "Four Tet", "vulf": "Vulfpeck"})
    state = State(tmp_path / "events.db")
    state.delivered(state.observe([both]))
    # The source that linked Vulfpeck is down for a run, then back.
    assert state.observe([{**both, "artists": {"four": "Four Tet"}}]) == []
    assert state.observe([both]) == []
    assert state.observe([{**both, "artists": {**both["artists"], "new": "New"}}])[0][1] is True
    state.close()


def json_reader(cls, handler, path=None, **options):
    return cls(cache_path=path, client=httpx.Client(transport=httpx.MockTransport(handler)),
               sleep=lambda _: None, **options)


def livesic_row(i, artist="Four Tet"):
    return {"id": i, "titulo": f"{artist} en directo", "fecha_inicio": "2027-03-19T21:00:00+01:00",
            "url": f"https://livesic.com/evento/{i}", "entradas_url": "https://tickets.example/x",
            "calendario": {"google": "long"}, "artista": {"id": 1, "nombre": artist, "slug": "four-tet"},
            "sala": {"nombre": "Sala Pelícano", "municipio": "A Coruña", "codigo_postal": "15006",
                     "provincia": "A Coruña", "region": "Galicia", "pais": "España"}}


def test_livesic_pages_restart_on_count_change_and_cache(tmp_path):
    totals = iter([3, 4, 4, 4])
    pages = {0: [livesic_row(1), livesic_row(2)], 2: [livesic_row(3), livesic_row(4)]}
    def handle(request):
        offset = int(request.url.params["desplazamiento"])
        assert request.url.params["disciplina"] == "musica" and request.url.params["hasta"] == "2027-12-10"
        rows = pages.get(offset, [])
        return httpx.Response(200, json={"datos": rows, "total": next(totals), "hay_mas": offset == 0})
    p = json_reader(Livesic, handle, tmp_path / "livesic.json")
    events = p.events(START, END)
    assert [e["id"] for e in events] == ["1", "2", "3", "4"] and p.requests == 4 and "calendario" not in events[0]
    cached = json_reader(Livesic, lambda _: pytest.fail("fresh cache should not request"), tmp_path / "livesic.json")
    assert cached.events(START, END) == events and cached.cache_used


def test_livesic_short_result_is_incomplete():
    def handle(request):
        return httpx.Response(200, json={"datos": [livesic_row(1)], "total": 5, "hay_mas": False})
    with pytest.raises(ProviderError, match="fewer events"):
        json_reader(Livesic, handle).events(START, END)


def test_livesic_selection(spain):
    index = ArtistIndex([Artist("four", "Four Tet")])
    rows = json_reader(Livesic, lambda _: httpx.Response(200, json={
        "datos": [livesic_row(1), livesic_row(2, "Unknown")], "total": 2, "hay_mas": False})).events(START, END)
    events, unresolved, _ = select_livesic_events(rows, index, START, END, spain)
    first = events[0]
    assert (first["id"], first["date"], first["time"], first["city"], first["highlight"]) == (
        "livesic:1", "2027-03-19", "21:00:00", "A Coruña", "A Coruña · Galicia")
    assert first["artists"] == {"four": "Four Tet"} and first["url"] == "https://tickets.example/x"
    assert events[1]["artists"] == {} and unresolved[0]["name"] == "Unknown"


def xceed_event(id, starting, lineup=("Four Tet",), city="barcelona", country="ES"):
    return {"id": id, "legacyId": 7, "name": "Night", "slug": "night", "startingTime": starting,
            "venueIsSecret": False, "coverUrl": "x",
            "venue": {"name": "Razzmatazz", "address": "Carrer dels Almogàvers, 122, 08018 Barcelona",
                      "city": {"name": "Barcelona", "slug": city, "timezone": "Europe/Madrid",
                               "country": {"isoCode": country}}},
            "lineup": [{"id": "a", "name": n, "isGeneric": False} for n in lineup]}


def test_xceed_cities_paging_window_and_selection(spain):
    start = int(START.timestamp())
    cities = [{"id": "bcn", "country": {"isoCode": "ES"}}, {"id": "ldn", "country": {"isoCode": "GB"}}]
    events = [xceed_event(str(i), start + 3600 + i) for i in range(500)] + [xceed_event("late", start + 400 * 86400)]
    def handle(request):
        params = request.url.params
        offset = int(params["offset"])
        if request.url.path.endswith("/cities"):
            return httpx.Response(200, json={"data": cities})
        assert params["cities"] == "bcn" and params["startTime"] == str(start)
        return httpx.Response(200, json={"data": events[offset:offset + 500]})
    p = json_reader(Xceed, handle)
    rows = p.events(START, END)
    assert len(rows) == 500 and p.requests == 3
    selected, _, _ = select_xceed_events(rows[:1], ArtistIndex([Artist("four", "Four Tet")]), START, END, spain)
    event = selected[0]
    assert (event["date"], event["time"], event["city"], event["highlight"]) == (
        "2026-12-10", "02:00:00", "Barcelona", "Barcelona")
    assert event["artists"] == {"four": "Four Tet"} and event["url"] == "https://xceed.me/en/barcelona/event/night/7"


FEED = """BEGIN:VCALENDAR\r
BEGIN:VEVENT\r
UID:111\r
SUMMARY:Concerto de BUNBURY\\, gira\r
LOCATION:Coliseum\r
URL:/cultura/gl/axenda/historico/detalle-asset/bunbury/suceso/111\r
DTSTART:20261218\r
DESCRIPTION:<section class="horario"><div><p>(apertura de portas: 19.30 h)</p><p>21.00 h</p></div></section>\r
 <p property="location" typeof="Place"><span property='name'>Coliseum</span><span property='streetAddress'>R\r
 úa Francisco Pérez Carballo 2. </span><span property='postalCode'>15008 </span><span property='addressLo\r
 cality'>A Coruña</span></p>\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:222\r
SUMMARY:Cancelación - RAPHAELísimo\r
DTSTART:20261121\r
DTEND:20261211\r
DTADHOC:20261121,20261211\r
DESCRIPTION:\r
END:VEVENT\r
BEGIN:VEVENT\r
UID:333\r
SUMMARY:Audición de piano\r
DTSTART:20261210T190000Z\r
DESCRIPTION:\r
END:VEVENT\r
END:VCALENDAR\r
"""


def test_coruna_feed_times_ranges_and_status(spain):
    raw = parse_feed(FEED)
    assert raw[0]["title"] == "Concerto de BUNBURY, gira" and raw[0]["time"] == "21:00:00"
    assert (raw[0]["venue"], raw[0]["postal"], raw[0]["address"]) == ("Coliseum", "15008", "Rúa Francisco Pérez Carballo 2")
    assert raw[1]["dates"] == ["2026-11-21", "2026-12-11"] and raw[1]["status"] == "cancelled"
    assert raw[2]["time"] == "19:00:00"  # the feed's Z is local time
    events, _, _ = select_coruna_events(raw, ArtistIndex([]), START, END, spain)
    assert [e["id"] for e in events] == ["coruna:111", "coruna:222:2026-12-11", "coruna:333"]
    assert events[0]["highlight"] == "A Coruña · Galicia" and events[0]["artists"] == {}
    assert events[0]["url"].startswith("https://www.coruna.gal/cultura/")


def test_coruna_feed_failures():
    with pytest.raises(ProviderError, match="no calendar"):
        json_reader(Coruna, lambda _: httpx.Response(200, text="<html>error</html>")).events()
    with pytest.raises(ProviderError, match="incomplete"):
        json_reader(Coruna, lambda _: httpx.Response(200, text="BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:1\nEND:VEVENT")).events()


def test_sync_saves_unmatched_listings_and_merges_new_sources(tmp_path):
    library = tmp_path / "navidrome.db"
    db = sqlite3.connect(library)
    db.execute("CREATE TABLE artist(id TEXT, name TEXT, mbz_artist_id TEXT, missing INTEGER)")
    db.execute("INSERT INTO artist VALUES('four','Four Tet','',0)")
    db.commit()
    db.close()

    def fake(rows, fail=False):
        class Source:
            requests, cache_used = 1, False
            def __init__(self, **options): pass
            def events(self, start, end):
                if fail:
                    raise ProviderError("Xceed HTTP 503; source unavailable")
                return rows
            def close(self): pass
        return Source

    class NoTicketmaster:
        requests = 0
        def __init__(self, key, **options): pass
        def events(self, start, end): return []
        def close(self): pass

    now = datetime.now(timezone.utc)
    day = (now + timedelta(days=30)).date().isoformat()
    livesic = [compact({**livesic_row(1), "fecha_inicio": f"{day}T21:00:00+01:00"}),
               compact({**livesic_row(2, "Nobody"), "fecha_inicio": f"{day}T21:00:00+01:00"})]
    coruna = [{"uid": "9", "title": "Four Tet en concerto", "dates": [day], "time": "21:00:00", "venue": "Pelícano",
               "address": "", "postal": "15006", "locality": "A Coruña", "status": "listed", "url": ""}]
    config = {"navidrome_db": library, "state_db": tmp_path / "events.db", "report": tmp_path / "latest.json",
              "livesic_enabled": True, "xceed_enabled": True, "coruna_enabled": True}
    report = sync(config, provider_factory=NoTicketmaster, livesic_factory=fake(livesic),
                  xceed_factory=fake([], fail=True), coruna_factory=fake(coruna))
    assert report["sources"]["Xceed"]["status"] == "unavailable" and report["sources"]["Livesic"]["status"] == "ok"
    assert report["matching_events"] == 1 and report["listings"] == {"saved": 3, "shows": 2}
    db = sqlite3.connect(config["state_db"])
    shows = dict(db.execute("SELECT id, show_id FROM listings"))
    assert shows["coruna:9"] == "livesic:1" and shows["livesic:2"] == "livesic:2"


def test_coruna_titles_name_library_artists(spain):
    index = ArtistIndex([Artist("bun", "Bunbury"), Artist("dave", "Dave"), Artist("kase", "Kase.O"),
                         Artist("raph", "Raphael")], {"coruna:raphael": None})
    raw = [{"uid": str(i), "title": title, "dates": ["2027-01-16"], "time": "21:00:00", "venue": "Coliseum",
            "address": "", "postal": "15008", "locality": "A Coruña", "status": "listed", "url": ""}
           for i, title in enumerate(["Concerto de BUNBURY - Nuevas Mutaciones", "Kase.O — Camisa de Fuerza",
                                      "Dave Brubeck tribute", "Raphael en concerto", "Bunburyano"])]
    events = select_coruna_events(raw, index, START, END, spain)[0]
    assert [e["artists"] for e in events] == [{"bun": "Bunbury"}, {"kase": "Kase.O"}, {}, {}, {}]
    assert events[0]["performers"] == ["Bunbury"]


def test_null_override_blocks_a_name_only_match():
    index = ArtistIndex([Artist("dave", "Dave")], {"xceed:dj-dave": None})
    assert index.match({"id": "xceed:dj-dave", "name": "Dave"}) == (None, None)
    assert index.match({"id": "livesic:dave", "name": "Dave"})[0].id == "dave"
