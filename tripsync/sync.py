"""One-way sync of an ICS feed into a dedicated Google Calendar, plus the
background worker that runs it on a schedule or on demand."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from googleapiclient.errors import HttpError

from .config import Config, Feed
from .ics import FetchError, fetch_ics, parse_ics

log = logging.getLogger("tripsync")

# Private extended properties stamped on every event we manage. Only events
# carrying P_SRC=<feed id> are ever updated or deleted.
P_SRC, P_UID, P_HASH = "tgs_src", "tgs_uid", "tgs_hash"
BODY_VERSION = "1"  # bump to force a rewrite of every event
RETRIES = 4


def event_id_for(feed_id: str, uid: str) -> str:
    """Deterministic Google event id (base32hex, lowercase) so inserts are idempotent."""
    digest = hashlib.sha256(f"{feed_id}\x00{uid}".encode()).digest()[:20]
    return base64.b32hexencode(digest).decode().lower()


def body_hash(body: dict) -> str:
    blob = json.dumps(body, sort_keys=True, ensure_ascii=False) + BODY_VERSION
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


# Google Calendar's 24 default event colors. Calendars carry them as unnamed labels,
# so a name here is resolved by its hex color.
GOOGLE_COLORS = {
    "tomato": "#d50000", "flamingo": "#e67c73", "tangerine": "#f4511e", "banana": "#f6bf26",
    "sage": "#33b679", "basil": "#0b8043", "peacock": "#039be5", "blueberry": "#3f51b5",
    "lavender": "#7986cb", "grape": "#8e24aa", "graphite": "#616161", "radicchio": "#ad1457",
    "cherry blossom": "#d81b60", "pumpkin": "#ef6c00", "mango": "#f09300", "citron": "#e4c441",
    "avocado": "#c0ca33", "pistachio": "#7cb342", "eucalyptus": "#009688", "cobalt": "#4285f4",
    "wisteria": "#b39ddb", "amethyst": "#9e69af", "birch": "#a79b8e", "cocoa": "#795548",
}
COLOR_NAMES = {v: k.title() for k, v in GOOGLE_COLORS.items()}


class LabelError(RuntimeError):
    pass


def resolve_label(service, calendar_id: str, spec: str) -> str:
    """Map a label name, "#rrggbb" color or label id to the calendar's label id."""
    if UUID_RE.match(spec):
        return spec
    try:
        cal = service.calendars().get(calendarId=calendar_id).execute(num_retries=RETRIES)
    except HttpError as e:
        raise LabelError(f"can't read this calendar's labels (HTTP {_status(e)}); put the label's id "
                         f"in label: instead (find it with: python -m tripsync.labels)") from None
    labels = (cal.get("labelProperties") or {}).get("eventLabels") or []
    want = spec.strip().lower()
    for lab in labels:  # a label's own name wins over a built-in color name
        if want == (lab.get("name") or "").strip().lower():
            return lab["id"]
    want = GOOGLE_COLORS.get(want, want)
    for lab in labels:
        if want == (lab.get("backgroundColor") or "").lower():
            return lab["id"]
    have = ", ".join(f"{lab.get('name') or COLOR_NAMES.get((lab.get('backgroundColor') or '').lower(), '(unnamed)')} "
                     f"{lab.get('backgroundColor', '')}".strip()
                     for lab in labels) or "none"
    raise LabelError(f"label {spec!r} not found on this calendar (labels it has: {have})")


def _status(e: HttpError) -> int:
    return int(getattr(e, "status_code", None) or e.resp.status)


def _event_end(ev: dict) -> datetime | None:
    end = ev.get("end") or {}
    try:
        if "dateTime" in end:
            dt = datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00"))
            if dt.tzinfo is None:
                try:
                    dt = dt.replace(tzinfo=ZoneInfo(end.get("timeZone") or "UTC"))
                except Exception:
                    dt = dt.replace(tzinfo=timezone.utc)
            return dt
        if "date" in end:
            d = date.fromisoformat(end["date"])
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    except ValueError:
        return None
    return None


@dataclass
class SyncResult:
    created: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    kept_past: int = 0
    feed_events: int = 0
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"{self.feed_events} in feed: {self.created} created, {self.updated} updated, "
                f"{self.deleted} deleted, {self.unchanged} unchanged, {self.kept_past} past kept")


def list_managed(service, calendar_id: str, feed_id: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    token = None
    while True:
        resp = service.events().list(
            calendarId=calendar_id,
            privateExtendedProperty=f"{P_SRC}={feed_id}",
            showDeleted=False,
            maxResults=2500,
            pageToken=token,
        ).execute(num_retries=RETRIES)
        for ev in resp.get("items", []):
            uid = ((ev.get("extendedProperties") or {}).get("private") or {}).get(P_UID)
            if uid:
                out[uid] = ev
        token = resp.get("nextPageToken")
        if not token:
            return out


def sync_feed(service, feed: Feed, cfg: Config, *, ics_text: str | None = None,
              now: datetime | None = None) -> SyncResult:
    now = now or datetime.now(timezone.utc)
    if ics_text is None:
        ics_text = fetch_ics(feed.ics_url, cfg.fetch_timeout_seconds, cfg.max_feed_bytes)
    wanted, warnings = parse_ics(ics_text, cfg.timezone, feed.show_as)
    res = SyncResult(feed_events=len(wanted), warnings=warnings)
    label_id = resolve_label(service, feed.calendar_id, feed.label) if feed.label else None
    lv = {"eventLabelVersion": 1} if label_id else {}
    existing = list_managed(service, feed.calendar_id, feed.id)
    events = service.events()

    for uid, pe in wanted.items():
        body = dict(pe.body)
        if feed.title_prefix:
            body["summary"] = feed.title_prefix + body["summary"]
        if label_id:
            body["eventLabelId"] = label_id
        elif feed.color_id:
            body["colorId"] = feed.color_id
        h = body_hash(body)
        body["extendedProperties"] = {"private": {P_SRC: feed.id, P_UID: uid, P_HASH: h}}
        cur = existing.get(uid)
        if cur is not None:
            if (cur.get("extendedProperties") or {}).get("private", {}).get(P_HASH) == h:
                res.unchanged += 1
                continue
            events.update(calendarId=feed.calendar_id, eventId=cur["id"],
                          body=body, **lv).execute(num_retries=RETRIES)
            res.updated += 1
            continue
        eid = event_id_for(feed.id, uid)
        try:
            events.insert(calendarId=feed.calendar_id,
                          body={**body, "id": eid}, **lv).execute(num_retries=RETRIES)
            res.created += 1
        except HttpError as e:
            if _status(e) != 409:
                raise
            # Same id existed before and was deleted; restore it in place.
            events.update(calendarId=feed.calendar_id, eventId=eid,
                          body={**body, "status": "confirmed"}, **lv).execute(num_retries=RETRIES)
            res.created += 1

    stale = {uid: ev for uid, ev in existing.items() if uid not in wanted}
    if stale and not wanted:
        res.warnings.append(f"feed is empty; not deleting {len(stale)} existing events as a precaution")
        return res
    for ev in stale.values():
        end = _event_end(ev)
        if cfg.keep_past_events and end is not None and end < now:
            res.kept_past += 1
            continue
        try:
            events.delete(calendarId=feed.calendar_id, eventId=ev["id"]).execute(num_retries=RETRIES)
        except HttpError as e:
            if _status(e) not in (404, 410):
                raise
        res.deleted += 1
    return res


# ----------------------------------------------------------------- sharing --

def audit_sharing(service, feed: Feed, service_account_email: str) -> dict:
    """Report who can see the calendar; optionally fix it to match the config.

    Returns {"available": bool, "error": str|None, "rows": [...], "problems": int}.
    Listing ACLs needs the service account to have "Make changes and manage sharing".
    """
    try:
        rules = service.acl().list(calendarId=feed.calendar_id).execute(num_retries=RETRIES).get("items", [])
    except HttpError as e:
        if _status(e) in (403, 404):
            if feed.sharing is None:
                return None  # sharing not managed here and no permission to look: say nothing
            return {"available": False, "problems": 0, "rows": [],
                    "error": "Give the service account “Make changes and manage sharing” to audit sharing."}
        raise

    sa = service_account_email.lower()
    want: dict[str, str] = {}
    if feed.sharing:
        want.update({e: "reader" for e in feed.sharing.readers})
        want.update({e: "writer" for e in feed.sharing.writers})
    enforce = bool(feed.sharing and feed.sharing.enforce)
    acl = service.acl()
    rows, seen, problems = [], set(), 0

    for r in rules:
        stype = r.get("scope", {}).get("type")
        who = (r.get("scope", {}).get("value") or "").lower()
        role = r.get("role", "none")
        status, action = "ok", None
        if stype == "default":
            if role != "none":
                status, action = "PUBLIC", "delete"
            else:
                continue
        elif stype == "domain":
            status, action = "domain-wide", "delete"
        elif role == "owner":
            status = "owner"
        elif who == sa:
            status = "sync service"
        elif who in want:
            seen.add(who)
            if role != want[who]:
                status, action = f"role should be {want[who]}", "patch"
        elif feed.sharing:
            status, action = "not in config", "delete"
        if action:
            problems += 1
            if enforce:
                try:
                    if action == "delete":
                        acl.delete(calendarId=feed.calendar_id, ruleId=r["id"]).execute(num_retries=RETRIES)
                    else:
                        acl.patch(calendarId=feed.calendar_id, ruleId=r["id"],
                                  body={"role": want[who]}).execute(num_retries=RETRIES)
                    status += " → fixed"
                except HttpError as e:
                    status += f" → fix failed (HTTP {_status(e)})"
        rows.append({"who": who or stype, "type": stype, "role": role, "status": status})

    for who, role in want.items():
        if who in seen:
            continue
        status = "missing"
        problems += 1
        if enforce:
            try:
                acl.insert(calendarId=feed.calendar_id, sendNotifications=True,
                           body={"role": role, "scope": {"type": "user", "value": who}}).execute(num_retries=RETRIES)
                status = "missing → shared"
            except HttpError as e:
                status = f"missing → share failed (HTTP {_status(e)})"
        rows.append({"who": who, "type": "user", "role": role, "status": status})

    return {"available": True, "error": None, "rows": rows, "problems": problems}


# ------------------------------------------------------------------ worker --

@dataclass
class FeedStatus:
    queued: bool = False
    running: bool = False
    last_started: datetime | None = None
    last_finished: datetime | None = None
    last_success: datetime | None = None
    last_summary: str = ""
    last_error: str = ""
    consecutive_failures: int = 0
    warnings: list[str] = field(default_factory=list)
    sharing: dict | None = None


class Syncer:
    """Single worker thread. All Google API calls happen on it (the client is not thread-safe)."""

    def __init__(self, cfg: Config, service, service_account_email: str, *, audit: bool = True):
        self.cfg = cfg
        self.service = service
        self.sa_email = service_account_email
        self.audit = audit
        self.status = {f.id: FeedStatus() for f in cfg.feeds}
        self.next_run: datetime | None = None
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sync-worker", daemon=True)
        self.heartbeat = time.monotonic()

    def start(self):
        self._thread.start()

    def alive(self) -> bool:
        return self._thread.is_alive()

    def request(self, feed_ids: list[str] | None = None) -> list[str]:
        ids = [f.id for f in self.cfg.feeds] if not feed_ids else [i for i in feed_ids if i in self.status]
        with self._lock:
            for i in ids:
                self._pending.add(i)
                self.status[i].queued = True
        self._wake.set()
        return ids

    def busy(self) -> bool:
        with self._lock:
            return bool(self._pending) or any(s.running for s in self.status.values())

    def _run(self):
        interval = self.cfg.interval_minutes * 60
        next_due = time.monotonic()  # sync immediately on start
        while True:
            self.heartbeat = time.monotonic()
            self.next_run = datetime.fromtimestamp(
                time.time() + max(0.0, next_due - time.monotonic()), timezone.utc)
            self._wake.wait(timeout=max(0.0, next_due - time.monotonic()))
            self._wake.clear()
            if time.monotonic() >= next_due:
                self.request()
                next_due = time.monotonic() + interval
            with self._lock:
                batch = [f for f in self.cfg.feeds if f.id in self._pending]
                self._pending.clear()
            for feed in batch:
                self._sync_one(feed)

    def _sync_one(self, feed: Feed):
        st = self.status[feed.id]
        with self._lock:
            st.queued, st.running = False, True
        st.last_started = datetime.now(timezone.utc)
        try:
            res = sync_feed(self.service, feed, self.cfg)
            st.last_summary, st.warnings, st.last_error = res.summary(), res.warnings, ""
            st.last_success = datetime.now(timezone.utc)
            st.consecutive_failures = 0
            log.info("[%s] %s", feed.id, res.summary())
            for w in res.warnings:
                log.warning("[%s] %s", feed.id, w)
        except FetchError as e:
            self._fail(feed, st, f"fetch failed: {e}")
        except LabelError as e:
            self._fail(feed, st, str(e))
        except HttpError as e:
            self._fail(feed, st, f"Google API error HTTP {_status(e)}: {e.reason}")
        except Exception as e:  # keep the worker alive no matter what
            self._fail(feed, st, f"{type(e).__name__}: {e}")
        if self.audit:
            try:
                st.sharing = audit_sharing(self.service, feed, self.sa_email)
                if st.sharing.get("problems"):
                    log.warning("[%s] sharing: %d issue(s)", feed.id, st.sharing["problems"])
            except Exception as e:
                st.sharing = {"available": False, "rows": [], "problems": 0,
                              "error": f"audit failed: {type(e).__name__}"}
        st.last_finished = datetime.now(timezone.utc)
        with self._lock:
            st.running = False

    @staticmethod
    def _fail(feed: Feed, st: FeedStatus, msg: str):
        st.last_error = msg
        st.consecutive_failures += 1
        log.error("[%s] %s", feed.id, msg)
