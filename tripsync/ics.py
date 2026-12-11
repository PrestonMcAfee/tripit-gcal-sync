"""Fetch and parse an iCalendar feed into Google Calendar event bodies.

Deliberately simple: one-off VEVENTs only. Recurring events (RRULE /
RECURRENCE-ID), which TripIt does not publish, are skipped with a warning.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import icalendar
import requests

USER_AGENT = "tripit-gcal-sync/1.0 (+self-hosted)"


class FetchError(RuntimeError):
    """Fetch failure. Messages never include the (secret) feed URL."""


def fetch_ics(url: str, timeout: int, max_bytes: int, session: requests.Session | None = None) -> str:
    s = session or requests.Session()
    headers = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache", "Pragma": "no-cache",
               "Accept": "text/calendar, */*;q=0.1"}
    try:
        with s.get(url, headers=headers, timeout=timeout, stream=True) as r:
            if r.status_code != 200:
                raise FetchError(f"feed returned HTTP {r.status_code}")
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > max_bytes:
                    raise FetchError(f"feed larger than {max_bytes} bytes")
    except requests.RequestException as e:
        # requests' messages embed the URL, which contains TripIt's private token.
        raise FetchError(f"network error ({type(e).__name__})") from None
    text = bytes(buf).decode("utf-8", errors="replace")
    if "BEGIN:VCALENDAR" not in text[:2048]:
        raise FetchError("response is not an iCalendar file (feed URL wrong or revoked?)")
    return text


@dataclass
class ParsedEvent:
    uid: str
    body: dict  # Google Calendar event resource fields we manage


def _valid_iana(tzid: str | None) -> bool:
    if not tzid:
        return False
    try:
        ZoneInfo(tzid)
        return True
    except Exception:
        return False


def _gtime(value, tzid: str | None, default_tz: str) -> dict:
    if isinstance(value, datetime):
        value = value.replace(microsecond=0)
        if value.tzinfo is None:  # floating time (or a TZID we couldn't resolve)
            tz = tzid if _valid_iana(tzid) else default_tz
            return {"dateTime": value.isoformat(), "timeZone": tz}
        if value.utcoffset() == timedelta(0) and not _valid_iana(tzid):
            return {"dateTime": value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        out = {"dateTime": value.isoformat()}
        if _valid_iana(tzid):
            out["timeZone"] = tzid
        return out
    if isinstance(value, date):
        return {"date": value.isoformat()}
    raise ValueError(f"unsupported date value {value!r}")


def _text(comp, name: str) -> str:
    v = comp.get(name)
    return str(v).strip() if v is not None else ""


def parse_ics(text: str, default_tz: str, show_as: str = "busy") -> tuple[dict[str, ParsedEvent], list[str]]:
    """Return ({uid: ParsedEvent}, warnings)."""
    cal = icalendar.Calendar.from_ical(text)
    events: dict[str, ParsedEvent] = {}
    warnings: list[str] = []

    for comp in cal.walk("VEVENT"):
        uid = _text(comp, "UID")
        summary = _text(comp, "SUMMARY") or "(no title)"
        if not uid:
            warnings.append(f"skipped event without UID: {summary[:60]}")
            continue
        if comp.get("RRULE") or comp.get("RDATE") or comp.get("RECURRENCE-ID"):
            warnings.append(f"skipped recurring event (unsupported): {summary[:60]}")
            continue
        if _text(comp, "STATUS").upper() == "CANCELLED":
            continue
        dtstart = comp.get("DTSTART")
        if dtstart is None:
            warnings.append(f"skipped event without DTSTART: {summary[:60]}")
            continue
        start_val = dtstart.dt
        dtend = comp.get("DTEND")
        if dtend is not None:
            end_val, end_tzid = dtend.dt, dtend.params.get("TZID")
        elif comp.get("DURATION") is not None:
            end_val, end_tzid = start_val + comp.get("DURATION").dt, dtstart.params.get("TZID")
        elif isinstance(start_val, datetime):
            end_val, end_tzid = start_val, dtstart.params.get("TZID")
        else:
            end_val, end_tzid = start_val + timedelta(days=1), None

        description = _text(comp, "DESCRIPTION")
        url = _text(comp, "URL")
        if url and url not in description:
            description = (description + "\n\n" + url).strip()

        body = {
            "summary": summary,
            "description": description,
            "location": _text(comp, "LOCATION"),
            "start": _gtime(start_val, dtstart.params.get("TZID"), default_tz),
            "end": _gtime(end_val, end_tzid, default_tz),
            "transparency": "transparent" if show_as == "free" else "opaque",
        }
        if uid in events:
            warnings.append(f"duplicate UID in feed, last one wins: {summary[:60]}")
        events[uid] = ParsedEvent(uid=uid, body=body)

    return events, warnings
