"""Livesic open data (https://livesic.com/datos-abiertos, CC BY 4.0): Spain's live music agenda."""

from .http import Reader
from .ticketmaster import ProviderError

URL = "https://livesic.com/api/opendata/v1/eventos"


def compact(row):
    artist, venue = row.get("artista") or {}, row.get("sala") or {}
    return {
        "id": str(row["id"]), "titulo": row["titulo"], "fecha_inicio": row["fecha_inicio"],
        "url": row.get("url") or "", "entradas_url": row.get("entradas_url") or "",
        "artista": {"slug": artist.get("slug") or "", "nombre": artist.get("nombre") or ""} if artist else None,
        "sala": {k: venue.get(k) or "" for k in ("nombre", "municipio", "codigo_postal", "provincia", "region", "pais")},
    }


class Livesic(Reader):
    name = "Livesic"

    def events(self, start, end):
        key = [start.date().isoformat(), end.date().isoformat()]
        cached = self.cached(key)
        if cached is not None:
            return cached
        # Listings change while we page; restart the sweep when the count shifts.
        for _ in range(3):
            events = self._sweep(*key)
            if events is not None:
                break
        else:
            raise ProviderError("Livesic result count kept changing; source incomplete")
        self.save(key, events)
        return events

    def _sweep(self, since, until):
        found, received, total = {}, 0, None
        while True:
            data = self.get_json(URL, {"disciplina": "musica", "desde": since, "hasta": until,
                                       "limite": 100, "desplazamiento": received})
            try:
                count, rows = int(data["total"]), data["datos"]
                if not isinstance(rows, list):
                    raise TypeError
                page = [compact(row) for row in rows if isinstance(row["titulo"], str)
                        and isinstance(row["fecha_inicio"], str) and row["id"]]
                if len(page) != len(rows):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ProviderError("Livesic returned incomplete event data") from None
            if total is not None and count != total:
                return None
            total = count
            received += len(rows)
            found.update((event["id"], event) for event in page)
            if received >= total:
                return list(found.values())
            if not rows or not data.get("hay_mas"):
                raise ProviderError("Livesic returned fewer events than it counted; source incomplete")
