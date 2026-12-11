import base64

from tripsync.config import Config, Feed
from tripsync.sync import Syncer
from tripsync.web import create_app


def make():
    cfg = Config(feeds=[Feed(id="me", name="My trips", calendar_id="c", ics_url="https://x")],
                 timezone="America/Los_Angeles")
    syncer = Syncer(cfg, service=None, service_account_email="sa@x")  # worker not started
    app = create_app(syncer, username="admin", password="correct horse battery")
    return syncer, app.test_client()


AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:correct horse battery").decode()}


def test_auth_required_and_health_open():
    _, c = make()
    assert c.get("/").status_code == 401
    assert c.get("/api/status").status_code == 401
    r = c.get("/", headers=AUTH)
    assert r.status_code == 200 and b"My trips" in r.data and b"https://x" not in r.data
    assert "default-src 'none'" in r.headers["Content-Security-Policy"]


def test_refresh_requires_csrf_and_same_origin():
    syncer, c = make()
    assert c.post("/refresh", headers=AUTH, data={}).status_code == 403
    page = c.get("/", headers=AUTH).data.decode()
    token = page.split('name="csrf" value="')[1].split('"')[0]
    bad = {**AUTH, "Origin": "https://evil.example"}
    assert c.post("/refresh", headers=bad, data={"csrf": token}).status_code == 403
    assert c.post("/api/refresh", headers=bad).status_code == 403
    r = c.post("/refresh", headers=AUTH, data={"csrf": token, "feed": "me"})
    assert r.status_code == 303 and syncer.status["me"].queued
    assert c.post("/api/refresh", headers=AUTH).get_json() == {"queued": ["me"]}
