import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from functools import partial

from . import USER_AGENT
from .coruna import Coruna
from .dice import SPAIN_PLACES, Dice, fill_cache
from .events import (select_coruna_events, select_dice_events, select_events, select_livesic_events,
                     select_ra_events, select_xceed_events)
from .livesic import Livesic
from .library import ArtistIndex, artist_file_catalogue, library_catalogue
from .notify import DEFAULT_NOTIFY_COMMAND, deliver, select_digest_dates, send_message, source_alert
from .region import Region
from .state import State, run_lock
from .ticketmaster import ProviderError, Ticketmaster
from .ra import ResidentAdvisor
from .xceed import Xceed


DEFAULT_CONFIG = Path(os.environ.get("CONCERT_ALERTS_CONFIG")
                      or Path.home() / ".config/concert-alerts/config.json")


def read_config(path):
    if path.stat().st_mode & 0o077:
        raise ValueError("Concert configuration must be private (chmod 600)")
    data = json.loads(path.read_text())
    Region.from_config(data)
    if not data.get("navidrome_db") and not data.get("artists_file"):
        raise ValueError("Set navidrome_db or artists_file")
    command = data.get("notify_command", list(DEFAULT_NOTIFY_COMMAND))
    if not command or not all(isinstance(part, str) and part for part in command):
        raise ValueError("notify_command must be a non-empty list of strings")
    data["notify_command"] = tuple(command)
    data["max_nationwide_dates"] = int(data.get("max_nationwide_dates", 3))
    for key in ("ra_enabled", "dice_enabled", "dice_notify", "livesic_enabled", "xceed_enabled", "coruna_enabled"):
        if not isinstance(data.get(key, False), bool):
            raise ValueError(f"{key} must be a JSON boolean")
    data["dice_page_budget"] = int(data.get("dice_page_budget", 150))
    if data["dice_page_budget"] < 0:
        raise ValueError("dice_page_budget must be non-negative")
    if data["max_nationwide_dates"] < 0:
        raise ValueError("max_nationwide_dates must be non-negative")
    base = path.parent
    for key, default in (("navidrome_db", None), ("artists_file", None),
                         ("state_db", "state/events.db"), ("report", "state/latest.json")):
        if data.get(key, default) is None:
            continue
        value = Path(data.get(key, default))
        data[key] = value if value.is_absolute() else (base / value).resolve()
    return data


def load_library(config):
    if config.get("artists_file"):
        return artist_file_catalogue(config["artists_file"])
    return library_catalogue(config["navidrome_db"])


def dice_options(config, region):
    places = config.get("dice_places") or (SPAIN_PLACES if region.country == "ES" else ())
    return {"places": places, "user_agent": config.get("user_agent", USER_AGENT)}


def sync(config, raw_events=None, send=False, provider_factory=Ticketmaster, ra_factory=ResidentAdvisor,
         dice_factory=Dice, livesic_factory=Livesic, xceed_factory=Xceed, coruna_factory=Coruna):
    region = Region.from_config(config)
    user_agent = config.get("user_agent", USER_AGENT)
    notify = partial(send_message, command=tuple(config.get("notify_command", DEFAULT_NOTIFY_COMMAND)))
    artists, library_issues = load_library(config)
    index = ArtistIndex(artists, config.get("artist_overrides"))
    if not index.artists:
        raise ValueError("No published library artists found; sync stopped")
    with run_lock(config["state_db"]):
        requests, sources, fetched = 0, {}, {}
        start = datetime.now(timezone.utc).replace(microsecond=0)
        end = start + timedelta(days=int(config.get("lookahead_days", 365)))
        cache = Path(config["state_db"]).parent

        def fetch(name, make, stats=lambda provider: {}):
            nonlocal requests
            provider = None
            try:
                provider = make()
                events = provider.events(start, end)
                sources[name] = {"status": "ok", "events": len(events), **stats(provider)}
                return events
            except (ProviderError, ValueError, OSError) as error:
                message = f"{name} cache unavailable" if isinstance(error, OSError) else str(error)
                sources[name] = {"status": "unavailable", "error": message}
                return []
            finally:
                if provider:
                    requests += getattr(provider, "requests", 0)
                    provider.close()

        cached = lambda provider: {"cached": provider.cache_used}
        if raw_events is None:
            raw_events = fetch("Ticketmaster", lambda: provider_factory(
                config.get("ticketmaster_api_key", ""), country=region.country))
            if config.get("ra_enabled", False):
                fetched["ra"] = fetch("Resident Advisor", lambda: ra_factory(
                    cache_path=cache / "ra-cache.json", country=region.country, user_agent=user_agent),
                    lambda p: {"cached": p.cache_used, "areas": p.areas,
                               "duplicate_rows": getattr(p, "duplicate_rows", 0)})
            if config.get("dice_enabled", False):
                fetched["dice"] = fetch("DICE", lambda: dice_factory(
                    cache_path=cache / "dice-cache.json", page_budget=config.get("dice_page_budget", 150),
                    **dice_options(config, region)), lambda p: {"pages_fetched": p.pages_fetched, "pending": p.pending})
            if config.get("xceed_enabled", False):
                fetched["xceed"] = fetch("Xceed", lambda: xceed_factory(
                    cache_path=cache / "xceed-cache.json", country=region.country, user_agent=user_agent), cached)
            if config.get("livesic_enabled", False):
                fetched["livesic"] = fetch("Livesic", lambda: livesic_factory(
                    cache_path=cache / "livesic-cache.json", user_agent=user_agent), cached)
            if config.get("coruna_enabled", False):
                fetched["coruna"] = fetch("A Coruña agenda", lambda: coruna_factory(user_agent=user_agent))
            if not any(source["status"] == "ok" for source in sources.values()):
                raise ProviderError("All configured event sources are unavailable; no notifications sent")
        # Order sets which source names a show seen in several.
        listings, unresolved, unknown_locations = select_events(raw_events, index, region)
        for key, select in (("ra", select_ra_events), ("dice", select_dice_events), ("xceed", select_xceed_events),
                            ("livesic", select_livesic_events), ("coruna", select_coruna_events)):
            selected, issues, locations = select(fetched.get(key, []), index, start, end, region)
            listings.extend(selected)
            unresolved.extend(issues)
            unknown_locations.extend(locations)
        events = [event for event in listings if event["artists"]]
        state = State(config["state_db"])
        try:
            shows = state.save_listings(listings)
            events, duplicates = state.reconcile(events)
            events.sort(key=lambda e: (not bool(e["highlight"]), e["date"], e["name"], e["id"]))
            pending = state.observe(events)
            # DICE dates stay in the report but out of notifications until dice_notify is enabled.
            held = [] if config.get("dice_notify", False) else [p for p in pending if p[0]["source"] == "DICE"]
            pending = [p for p in pending if p not in held]
            visible, hidden = select_digest_dates(pending, events, config.get("max_nationwide_dates", 3))
            report = {
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "mode": "send" if send else "dry-run", "library_artists": len(index.artists),
                "provider_events": len(raw_events) + sum(map(len, fetched.values())), "provider_requests": requests,
                "listings": {"saved": len(listings), "shows": shows},
                "matching_events": len(events), "pending_notifications": len(visible),
                "hidden_notifications": len(hidden), "held_notifications": len(held),
                "events": events, "unresolved_artists": unresolved,
                "library_issues": library_issues,
                "unknown_locations": unknown_locations,
                "sources": sources, "duplicates": duplicates,
                # Non-secret settings readers need to reproduce the digest view.
                "settings": {"lookahead_days": int(config.get("lookahead_days", 365)),
                             "max_nationwide_dates": int(config.get("max_nationwide_dates", 3))},
                "coverage": "Only successful sources are included; unlinked artists and other event platforms may be missing.",
                "sent_events": 0,
            }
            # Save the reviewable report before any external delivery.
            write_report(config["report"], report)
            if send:
                report["sent_events"] = deliver(
                    visible, state, send=notify, lookahead_days=int(config.get("lookahead_days", 365)),
                    catalogue=events, max_nationwide_dates=config.get("max_nationwide_dates", 3))
                write_report(config["report"], report)
                # A partial check still succeeds, so say so rather than only recording it.
                alert = source_alert(sources)
                if alert:
                    notify(alert)
            return report
        finally:
            state.close()


def write_report(path, report):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


GENERIC_FAILURE = ("Concert sync failed. Check private configuration, library access and provider "
                   "availability; no incomplete fetch is notified.")
# Our own RuntimeError messages; anything else may carry paths or URLs and gets the generic text.
SAFE_RUNTIME_PREFIXES = ("Notifier ", "Notification delivery failed", "Another concert sync")


def write_status(config, mode, error="", sources=None):
    """Last run outcome beside the report, so a failed run is visible even when the notifier is not."""
    status = {"finished_at": datetime.now(timezone.utc).isoformat(), "mode": mode, "ok": not error,
              "error": error, "unavailable_sources": sorted(
                  name for name, info in (sources or {}).items() if info.get("status") != "ok")}
    try:
        write_report(Path(config["report"]).with_name("run-status.json"), status)
    except OSError:
        pass


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="concert-alerts",
                                     description="Concert alerts for your library's artists; dry-run by default")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("library", help="Check read-only library access")
    run = sub.add_parser("sync", help="Find matching events and write a private report")
    run.add_argument("--send", action="store_true", help="Deliver pending events through notify_command")
    run.add_argument("--events-file", type=Path, help="Offline Ticketmaster event array; cannot be used with --send")
    warm = sub.add_parser("dice-cache", help="Fill the DICE page cache without matching or sending")
    warm.add_argument("--pages", type=int, default=1500, help="Maximum event pages to fetch")
    args = parser.parse_args(argv)
    if args.command == "sync" and args.send and args.events_file:
        parser.error("--events-file is dry-run only")
    config = None
    mode = "send" if getattr(args, "send", False) else "dry-run"

    def failed(message):
        print(message, file=sys.stderr)
        if config is not None and args.command == "sync":
            write_status(config, mode, message)
        return 1

    try:
        config = read_config(args.config)
        if args.command == "dice-cache":
            with run_lock(config["state_db"]):
                print(json.dumps(fill_cache(Path(config["state_db"]).parent / "dice-cache.json", args.pages,
                                            **dice_options(config, Region.from_config(config)))))
            return 0
        if args.command == "library":
            artists, issues = load_library(config)
            print(json.dumps({"library_artists": len(artists), "library_issues": issues,
                              "sample": [a.name for a in artists[:10]]}, ensure_ascii=False))
            return 0
        if not 1 <= int(config.get("lookahead_days", 365)) <= 730:
            raise ValueError("lookahead_days must be between 1 and 730")
        raw = json.loads(args.events_file.read_text()) if args.events_file else None
        if raw is not None and not isinstance(raw, list):
            raise ValueError("Event fixture must be a JSON array")
        report = sync(config, raw, args.send)
        write_status(config, mode, sources=report["sources"])
        print(json.dumps({k: report[k] for k in ("mode", "library_artists", "provider_events", "matching_events", "pending_notifications", "sent_events")}))
        print(f"Report: {config['report']}")
        return 0
    except ProviderError as error:
        return failed(str(error))
    except RuntimeError as error:
        return failed(str(error) if str(error).startswith(SAFE_RUNTIME_PREFIXES) else GENERIC_FAILURE)
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
        # HTTP exceptions and malformed configuration can contain credential-bearing URLs.
        return failed(GENERIC_FAILURE)


if __name__ == "__main__":
    raise SystemExit(main())
