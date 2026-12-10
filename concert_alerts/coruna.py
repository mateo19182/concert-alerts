"""A Coruña city council culture agenda: the iCal feed behind its calendar, Concertos category.

The feed names no performers, so these listings are saved and merged but match no artist alone.
"""

import re
from html import unescape

from .http import Reader
from .ticketmaster import ProviderError

FEED = "https://www.coruna.gal/buscadorresultadoical/es"
LIMIT = 500
PARAMS = {
    "site": "cultura", "categoriaID": "1416881828804", "categoriaTipo": "Suceso", "argIdioma": "gl",
    "parametros": "DateRange,EventoNoPasado", "argOrden": "Fecha_Fin,ascending", "argNumResultados": str(LIMIT),
    "textoBuscar": "",
    # Asks for the venue, address and timetable inside each DESCRIPTION.
    "argPlantItem": "camposIcal=titulo#fechasInscripcion#imagen#Entradilla#EstadoEvento#Horario#Precio#PaginaWeb#ubicacion",
}


def _text(value):
    value = re.sub(r"\\([,;\\])", r"\1", value or "").replace("\\n", " ")
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", value))).strip()


def _field(html, name):
    found = re.search(rf"property='{name}'[^>]*>(.*?)</span>", html, re.S)
    return _text(found.group(1)).rstrip(". ") if found else ""


def start_time(html):
    """First clock time in the timetable that is not the doors opening, as HH:MM:00."""
    section = re.search(r'<section class="horario">(.*?)</section>', html, re.S)
    for paragraph in re.findall(r"<p>(.*?)</p>", section.group(1), re.S) if section else []:
        if re.search(r"apertura|portas|puertas", paragraph, re.I):
            continue
        found = re.search(r"\b([01]?\d|2[0-3])[.:h](\d{2})\b", paragraph)
        if found:
            return f"{int(found.group(1)):02d}:{found.group(2)}:00"
    return ""


def parse_feed(text):
    events = []
    # Unfold continuation lines (RFC 5545) before splitting into properties.
    text = re.sub(r"\r?\n[ \t]", "", text)
    for block in re.findall(r"BEGIN:VEVENT\r?\n(.*?)END:VEVENT", text, re.S):
        fields = {}
        for line in block.splitlines():
            name, _, value = line.partition(":")
            fields.setdefault(name.split(";", 1)[0], value)
        uid, start = fields.get("UID", "").strip(), fields.get("DTSTART", "").strip()
        if not uid or not re.match(r"\d{8}", start):
            raise ValueError
        html = fields.get("DESCRIPTION", "")
        title = _text(fields.get("SUMMARY"))
        # A range lists its actual dates in DTADHOC; never expand it into daily shows.
        days = re.findall(r"\d{8}", fields.get("DTADHOC", "")) or [start[:8]]
        clock = start_time(html) or (f"{start[9:11]}:{start[11:13]}:00" if "T" in start else "")
        status = ("cancelled" if re.search(r"cancela", title, re.I)
                  else "postponed" if re.search(r"apraza|aplaza", title, re.I) else "listed")
        url = fields.get("URL", "").strip()
        events.append({
            "uid": uid, "title": title, "dates": [f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in days], "time": clock,
            "venue": _field(html, "name") or _text(fields.get("LOCATION")),
            "address": _field(html, "streetAddress"), "postal": _field(html, "postalCode"),
            "locality": _field(html, "addressLocality") or "A Coruña", "status": status,
            "url": "https://www.coruna.gal" + url if url.startswith("/") else "",
        })
    return events


class Coruna(Reader):
    name = "A Coruña agenda"

    def __init__(self, **options):
        super().__init__(**{"timeout": 120, **options})

    def events(self, start=None, end=None):
        text = self.get(FEED, PARAMS).text
        if "BEGIN:VCALENDAR" not in text:
            raise ProviderError("A Coruña agenda returned no calendar; source unavailable")
        try:
            events = parse_feed(text)
        except ValueError:
            raise ProviderError("A Coruña agenda returned incomplete event data") from None
        if len(events) >= LIMIT:
            raise ProviderError("A Coruña agenda hit its result limit; source incomplete")
        return events
