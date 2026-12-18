import copy
from datetime import datetime, timezone

import httplib2
import pytest
from googleapiclient.errors import HttpError

from tripsync.config import Config, Feed, Sharing
from tripsync.ics import parse_ics
from tripsync.sync import P_SRC, audit_sharing, event_id_for, sync_feed

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//TripIt//EN
BEGIN:VEVENT
UID:trip-1@tripit.com
DTSTART;VALUE=DATE:20270110
DTEND;VALUE=DATE:20270114
SUMMARY:Boston\\, MA (trip)
LOCATION:Boston, MA
DESCRIPTION:View on TripIt: https://www.tripit.com/trip/show/id/1
END:VEVENT
BEGIN:VEVENT
UID:flight-1@tripit.com
DTSTART:20270110T160000Z
DTEND:20270111T003000Z
SUMMARY:AS 12 SFO to BOS
LOCATION:San Francisco (SFO)
END:VEVENT
BEGIN:VEVENT
UID:hotel-1@tripit.com
DTSTART;TZID=America/New_York:20270110T150000
DTEND;TZID=America/New_York:20270110T160000
SUMMARY:Check-in: Hotel
END:VEVENT
BEGIN:VEVENT
UID:floating-1@tripit.com
DTSTART:20270111T090000
SUMMARY:Floating
END:VEVENT
BEGIN:VEVENT
UID:rr@tripit.com
DTSTART:20270111T090000Z
RRULE:FREQ=DAILY
SUMMARY:Recurring
END:VEVENT
END:VCALENDAR
"""


def http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


class Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self, num_retries=0):
        return self.fn()


class FakeEvents:
    def __init__(self, store):
        self.s = store
        self.calls = []
        self.kw = []

    def list(self, calendarId, privateExtendedProperty, showDeleted, maxResults, pageToken):
        k, v = privateExtendedProperty.split("=", 1)
        items = [copy.deepcopy(e) for e in self.s.setdefault(calendarId, {}).values()
                 if e.get("status") != "cancelled"
                 and e.get("extendedProperties", {}).get("private", {}).get(k) == v]
        return Req(lambda: {"items": items})

    def insert(self, calendarId, body, **kw):
        def go():
            self.kw.append(kw)
            cal = self.s.setdefault(calendarId, {})
            if body["id"] in cal:
                raise http_error(409)
            cal[body["id"]] = copy.deepcopy(body)
            self.calls.append(("insert", body["id"]))
            return body
        return Req(go)

    def update(self, calendarId, eventId, body, **kw):
        def go():
            self.kw.append(kw)
            self.s[calendarId][eventId] = {**copy.deepcopy(body), "id": eventId}
            self.calls.append(("update", eventId))
            return body
        return Req(go)

    def delete(self, calendarId, eventId):
        def go():
            self.s[calendarId][eventId]["status"] = "cancelled"
            self.calls.append(("delete", eventId))
        return Req(go)


class FakeAcl:
    def __init__(self, rules):
        self.rules = rules
        self.calls = []

    def list(self, calendarId):
        return Req(lambda: {"items": copy.deepcopy(self.rules)})

    def delete(self, calendarId, ruleId):
        return Req(lambda: self.calls.append(("delete", ruleId)))

    def patch(self, calendarId, ruleId, body):
        return Req(lambda: self.calls.append(("patch", ruleId, body["role"])))

    def insert(self, calendarId, sendNotifications, body):
        return Req(lambda: self.calls.append(("insert", body["scope"]["value"], body["role"])))


class FakeService:
    def __init__(self, rules=None):
        self.store = {}
        self._events = FakeEvents(self.store)
        self._acl = FakeAcl(rules or [])

    def events(self):
        return self._events

    def acl(self):
        return self._acl

    labels = []

    def calendars(self):
        svc = self

        class C:
            def get(self, calendarId):
                return Req(lambda: {"id": calendarId, "labelProperties": {"eventLabels": svc.labels}})
        return C()


FEED = Feed(id="me", name="Me", calendar_id="cal-me", ics_url="https://example.invalid/x.ics")
CFG = Config(feeds=[FEED], timezone="America/Los_Angeles")
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


def test_parse_ics():
    events, warnings = parse_ics(ICS, "America/Los_Angeles")
    assert set(events) == {"trip-1@tripit.com", "flight-1@tripit.com", "hotel-1@tripit.com", "floating-1@tripit.com"}
    assert any("recurring" in w for w in warnings)
    trip = events["trip-1@tripit.com"].body
    assert trip["summary"] == "Boston, MA (trip)"
    assert trip["start"] == {"date": "2027-01-10"} and trip["end"] == {"date": "2027-01-14"}
    assert events["flight-1@tripit.com"].body["start"] == {"dateTime": "2027-01-10T16:00:00Z"}
    hotel = events["hotel-1@tripit.com"].body["start"]
    assert hotel["timeZone"] == "America/New_York" and hotel["dateTime"].startswith("2027-01-10T15:00:00-05:00")
    fl = events["floating-1@tripit.com"].body
    assert fl["start"] == {"dateTime": "2027-01-11T09:00:00", "timeZone": "America/Los_Angeles"}
    assert fl["end"] == fl["start"]


def test_initial_then_idempotent_then_change_and_delete():
    svc = FakeService()
    r = sync_feed(svc, FEED, CFG, ics_text=ICS, now=NOW)
    assert (r.created, r.updated, r.deleted) == (4, 0, 0)
    assert event_id_for("me", "trip-1@tripit.com") in svc.store["cal-me"]

    r = sync_feed(svc, FEED, CFG, ics_text=ICS, now=NOW)
    assert (r.created, r.updated, r.deleted, r.unchanged) == (0, 0, 0, 4)

    changed = ICS.replace("AS 12 SFO to BOS", "AS 14 SFO to BOS").replace(
        "BEGIN:VEVENT\nUID:floating-1", "BEGIN:VEVENT\nUID:gone").replace(
        "UID:gone@tripit.com", "UID:new@tripit.com")
    r = sync_feed(svc, FEED, CFG, ics_text=changed, now=NOW)
    assert (r.created, r.updated, r.deleted, r.unchanged) == (1, 1, 1, 2)


def test_keep_past_events_and_reinsert_after_delete():
    svc = FakeService()
    sync_feed(svc, FEED, CFG, ics_text=ICS, now=NOW)
    without_trip = ICS.replace("UID:trip-1@tripit.com", "UID:trip-2@tripit.com")
    later = datetime(2027, 6, 1, tzinfo=timezone.utc)  # trip-1 is in the past now
    r = sync_feed(svc, FEED, CFG, ics_text=without_trip, now=later)
    assert r.kept_past == 1 and r.deleted == 0

    # Future event removed from feed -> deleted; re-added -> restored via 409 path.
    r = sync_feed(svc, FEED, CFG, ics_text=without_trip, now=NOW)
    assert r.deleted == 1
    r = sync_feed(svc, FEED, CFG, ics_text=ICS, now=NOW)
    assert r.created == 1
    assert svc.store["cal-me"][event_id_for("me", "trip-1@tripit.com")]["status"] == "confirmed"


def test_empty_feed_does_not_wipe_calendar():
    svc = FakeService()
    sync_feed(svc, FEED, CFG, ics_text=ICS, now=NOW)
    empty = "BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n"
    r = sync_feed(svc, FEED, CFG, ics_text=empty, now=NOW)
    assert r.deleted == 0 and any("empty" in w for w in r.warnings)


def test_feeds_sharing_a_calendar_do_not_touch_each_other():
    svc = FakeService()
    other = Feed(id="partner", name="K", calendar_id="cal-me", ics_url="https://x.invalid")
    sync_feed(svc, FEED, CFG, ics_text=ICS, now=NOW)
    sync_feed(svc, other, CFG, ics_text=ICS, now=NOW)
    assert len(svc.store["cal-me"]) == 8
    r = sync_feed(svc, other, CFG, ics_text="BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:k\nDTSTART:20270201T000000Z\nSUMMARY:k\nEND:VEVENT\nEND:VCALENDAR\n", now=NOW)
    assert r.deleted == 4
    live = [e for e in svc.store["cal-me"].values() if e.get("status") != "cancelled"]
    assert sum(e["extendedProperties"]["private"][P_SRC] == "me" for e in live) == 4


@pytest.mark.parametrize("enforce", [False, True])
def test_sharing_audit(enforce):
    rules = [
        {"id": "default", "scope": {"type": "default"}, "role": "reader"},
        {"id": "user:me@x.com", "scope": {"type": "user", "value": "me@x.com"}, "role": "owner"},
        {"id": "user:sa", "scope": {"type": "user", "value": "sync@proj.iam.gserviceaccount.com"}, "role": "writer"},
        {"id": "user:k", "scope": {"type": "user", "value": "partner@x.com"}, "role": "writer"},
        {"id": "user:old", "scope": {"type": "user", "value": "old@x.com"}, "role": "reader"},
    ]
    svc = FakeService(rules)
    feed = Feed(id="g", name="g", calendar_id="c", ics_url="https://x",
                sharing=Sharing(readers=["partner@x.com", "mom@x.com"], enforce=enforce))
    out = audit_sharing(svc, feed, "sync@proj.iam.gserviceaccount.com")
    status = {r["who"]: r["status"] for r in out["rows"]}
    assert status["default"].startswith("PUBLIC")
    assert status["me@x.com"] == "owner"
    assert status["sync@proj.iam.gserviceaccount.com"] == "sync service"
    assert status["partner@x.com"].startswith("role should be reader")
    assert status["old@x.com"].startswith("not in config")
    assert status["mom@x.com"].startswith("missing")
    assert out["problems"] == 4
    if enforce:
        assert ("delete", "default") in svc._acl.calls
        assert ("delete", "user:old") in svc._acl.calls
        assert ("patch", "user:k", "reader") in svc._acl.calls
        assert ("insert", "mom@x.com", "reader") in svc._acl.calls
        assert not any(c[1] in ("user:me@x.com", "user:sa") for c in svc._acl.calls)
    else:
        assert svc._acl.calls == []


def test_fetch_error_hides_url(monkeypatch):
    import requests
    from tripsync.ics import FetchError, fetch_ics
    secret = "https://www.tripit.com/feed/ical/private/SECRET-TOKEN/tripit.ics"

    class S:
        def get(self, url, **kw):
            raise requests.ConnectionError(f"Max retries exceeded with url: {url}")
    with pytest.raises(FetchError) as ei:
        fetch_ics(secret, 5, 1000, session=S())
    assert "SECRET" not in str(ei.value) and ei.value.__cause__ is None and ei.value.__suppress_context__


def test_prefix_and_color_into_shared_family_calendar():
    from tripsync.config import _color
    svc = FakeService()
    me = Feed(id="me", name="Me", calendar_id="ourfamily@gmail.com", ics_url="https://x",
              title_prefix="", color_id=_color("blueberry", "me"))
    k = Feed(id="partner", name="K", calendar_id="ourfamily@gmail.com", ics_url="https://x",
             title_prefix="Partner: ", color_id=_color("11", "k"))
    # A family event that the sync must never touch.
    svc.store["ourfamily@gmail.com"] = {"fam1": {"id": "fam1", "summary": "Soccer"}}
    sync_feed(svc, me, CFG, ics_text=ICS, now=NOW)
    sync_feed(svc, k, CFG, ics_text=ICS, now=NOW)
    cal = svc.store["ourfamily@gmail.com"]
    kev = cal[event_id_for("partner", "flight-1@tripit.com")]
    assert kev["summary"] == "Partner: AS 12 SFO to BOS" and kev["colorId"] == "11"
    assert cal[event_id_for("me", "flight-1@tripit.com")]["colorId"] == "9"
    empty_ish = "BEGIN:VCALENDAR\nBEGIN:VEVENT\nUID:z\nDTSTART:20270301T000000Z\nSUMMARY:z\nEND:VEVENT\nEND:VCALENDAR\n"
    sync_feed(svc, me, CFG, ics_text=empty_ish, now=NOW)
    sync_feed(svc, k, CFG, ics_text=empty_ish, now=NOW)
    assert cal["fam1"] == {"id": "fam1", "summary": "Soccer"}
    # Changing the prefix rewrites existing events.
    k2 = Feed(**{**k.__dict__, "title_prefix": "K: "})
    r = sync_feed(svc, k2, CFG, ics_text=empty_ish, now=NOW)
    assert r.updated == 1


def test_audit_silent_without_permission_when_unmanaged():
    class Denied(FakeService):
        def acl(self):
            class A:
                def list(self, calendarId):
                    def boom():
                        raise http_error(403)
                    return Req(boom)
            return A()
    assert audit_sharing(Denied(), FEED, "sa@x") is None


RAD = "0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0"


def test_label_by_name_hex_and_id():
    from tripsync.sync import LabelError
    svc = FakeService()
    svc.labels = [{"id": RAD, "name": "Radicchio", "backgroundColor": "#ad1457"}]
    for spec in ("radicchio", "#AD1457", RAD):
        svc.store.clear()
        feed = Feed(id="me", name="Me", calendar_id="fam", ics_url="https://x", label=spec)
        r = sync_feed(svc, feed, CFG, ics_text=ICS, now=NOW)
        ev = svc.store["fam"][event_id_for("me", "flight-1@tripit.com")]
        assert r.created == 4 and ev["eventLabelId"] == RAD and "colorId" not in ev
        assert svc._events.kw[-1] == {"eventLabelVersion": 1}
    # switching an existing feed from color to label rewrites its events once
    svc.store.clear()
    sync_feed(svc, Feed(id="me", name="Me", calendar_id="fam", ics_url="https://x", color_id="8"),
              CFG, ics_text=ICS, now=NOW)
    r = sync_feed(svc, Feed(id="me", name="Me", calendar_id="fam", ics_url="https://x", label="Radicchio"),
                  CFG, ics_text=ICS, now=NOW)
    assert r.updated == 4
    with pytest.raises(LabelError, match="Radicchio #ad1457"):
        sync_feed(svc, Feed(id="me", name="Me", calendar_id="fam", ics_url="https://x", label="Cobalt"),
                  CFG, ics_text=ICS, now=NOW)


def test_config_label_and_color_exclusive(tmp_path):
    from tripsync.config import ConfigError, load_config
    url = tmp_path / "u"
    url.write_text("https://x.invalid/f.ics")
    base = f"feeds:\n  - id: me\n    ics_url_file: {url}\n    calendar_id: c\n"
    (tmp_path / "a.yaml").write_text(base + "    label: Radicchio\n")
    assert load_config(tmp_path / "a.yaml").feeds[0].label == "Radicchio"
    (tmp_path / "b.yaml").write_text(base + "    label: Radicchio\n    color: peacock\n")
    with pytest.raises(ConfigError, match="not both"):
        load_config(tmp_path / "b.yaml")
    (tmp_path / "c.yaml").write_text(base + "    color: radicchio\n")
    with pytest.raises(ConfigError, match="use label"):
        load_config(tmp_path / "c.yaml")


def test_label_by_google_color_name_on_unnamed_labels():
    from tripsync.sync import LabelError
    svc = FakeService()
    svc.labels = [{"id": RAD, "backgroundColor": "#ad1457"},
                  {"id": "11111111-2222-4333-8444-555555555555", "backgroundColor": "#8e24aa"}]
    for spec in ("Radicchio", "radicchio", "#ad1457"):
        svc.store.clear()
        sync_feed(svc, Feed(id="me", name="Me", calendar_id="fam", ics_url="https://x", label=spec),
                  CFG, ics_text=ICS, now=NOW)
        assert svc.store["fam"][event_id_for("me", "flight-1@tripit.com")]["eventLabelId"] == RAD
    with pytest.raises(LabelError, match="Radicchio #ad1457"):
        sync_feed(svc, Feed(id="me", name="Me", calendar_id="fam", ics_url="https://x", label="cocoa"),
                  CFG, ics_text=ICS, now=NOW)
