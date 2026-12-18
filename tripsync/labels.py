"""List the color labels on each configured calendar.

    docker exec tripit-sync python -m tripsync.labels

Shows the labels defined on each calendar (name, color, id) and which labels
recent events use, so you can pick a value for a feed's `label:` setting.
"""
from __future__ import annotations

import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .config import load_config
from .sync import COLOR_NAMES


def main() -> int:
    cfg = load_config(os.environ.get("CONFIG_PATH", "/app/config.yaml"))
    creds = service_account.Credentials.from_service_account_file(
        os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "/run/secrets/google_service_account"),
        scopes=["https://www.googleapis.com/auth/calendar"])
    svc = build("calendar", "v3", credentials=creds, cache_discovery=False)

    for cal_id in dict.fromkeys(f.calendar_id for f in cfg.feeds):
        feeds = ", ".join(f.id for f in cfg.feeds if f.calendar_id == cal_id)
        print(f"\n== {cal_id}  (feeds: {feeds})")
        names: dict[str, str] = {}
        try:
            cal = svc.calendars().get(calendarId=cal_id).execute()
            labels = (cal.get("labelProperties") or {}).get("eventLabels") or []
            print(f"   Labels defined on this calendar: {len(labels)}")
            for lab in labels:
                name = lab.get("name") or COLOR_NAMES.get((lab.get("backgroundColor") or "").lower(), "(unnamed)")
                names[lab["id"]] = name
                print(f"     {name:<20} {lab.get('backgroundColor', ''):<9} {lab['id']}")
        except HttpError as e:
            print(f"   Can't read labels (HTTP {e.resp.status})")

        # Which labels are actually on recent events (e.g. one you colored by hand)?
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            resp = svc.events().list(calendarId=cal_id, timeMin=since, maxResults=500,
                                     singleEvents=True).execute()
        except HttpError as e:
            print(f"   Can't list events (HTTP {e.resp.status})")
            continue
        used: Counter = Counter()
        example: dict[str, str] = {}
        for ev in resp.get("items", []):
            key = ev.get("eventLabelId") and f"label {ev['eventLabelId']}" or (
                ev.get("colorId") and f"colorId {ev['colorId']}")
            if key:
                used[key] += 1
                example.setdefault(key, (ev.get("summary") or "")[:40])
        print("   Colors in use on events from the last 90 days:" if used else
              "   No recent events have their own color.")
        for key, n in used.most_common():
            lid = key.split(" ", 1)[1]
            label_name = f" = {names[lid]}" if key.startswith("label") and lid in names else ""
            print(f"     {key}{label_name}  ({n} events, e.g. \"{example[key]}\")")
    return 0


if __name__ == "__main__":
    sys.exit(main())
