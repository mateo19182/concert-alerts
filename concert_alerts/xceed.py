"""Xceed Open Event API (https://docs.xceed.me): club nights and festivals, no key required."""

from .http import Reader
from .ticketmaster import ProviderError

API = "https://events.xceed.me/v1"
PAGE = 500


def compact(row):
    venue = row["venue"]
    city = venue.get("city") or {}
    return {
        "id": row["id"], "legacyId": row.get("legacyId"), "name": row["name"], "slug": row.get("slug") or "",
        "startingTime": row["startingTime"], "venueIsSecret": bool(row.get("venueIsSecret")),
        "venue": {"name": venue.get("name") or "", "address": venue.get("address") or "",
                  "city": {"name": city.get("name") or "", "slug": city.get("slug") or "",
                           "timezone": city.get("timezone") or "",
                           "country": (city.get("country") or {}).get("isoCode") or ""}},
        "lineup": [{"id": a.get("id") or "", "name": a["name"]} for a in row.get("lineup") or []
                   if isinstance(a, dict) and a.get("name") and not a.get("isGeneric")],
    }


class Xceed(Reader):
    name = "Xceed"

    def __init__(self, country="ES", **options):
        super().__init__(**options)
        self.country = country

    def _pages(self, path, params):
        rows = []
        # The API reports no total: a short page is the end.
        for offset in range(0, 40 * PAGE, PAGE):
            data = self.get_json(f"{API}/{path}", {**params, "limit": PAGE, "offset": offset}).get("data")
            if not isinstance(data, list):
                raise ProviderError(f"Xceed returned invalid {path}; source incomplete")
            rows += data
            if len(data) < PAGE:
                return rows
        raise ProviderError(f"Xceed {path} paging did not end; source incomplete")

    def events(self, start, end):
        key = [self.country, start.date().isoformat(), end.date().isoformat()]
        cached = self.cached(key)
        if cached is not None:
            return cached
        cities = [city["id"] for city in self._pages("cities", {}) if isinstance(city, dict)
                  and ((city.get("country") or {}).get("isoCode") or "").upper() == self.country]
        if not cities:
            raise ProviderError("Xceed lists no cities in the configured country; source incomplete")
        found = {}
        try:
            for row in self._pages("events", {"startTime": int(start.timestamp()), "cities": ",".join(cities)}):
                if row["startingTime"] <= end.timestamp():
                    found[row["id"]] = compact(row)
        except (KeyError, TypeError, AttributeError):
            raise ProviderError("Xceed returned incomplete event data") from None
        events = list(found.values())
        self.save(key, events)
        return events
