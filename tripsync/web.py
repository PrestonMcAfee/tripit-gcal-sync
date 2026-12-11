"""Tiny status page with "Refresh now" buttons, protected by HTTP Basic auth and CSRF checks."""
from __future__ import annotations

import hmac
import secrets
import time
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request

from .sync import Syncer

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{% if busy %}<meta http-equiv="refresh" content="5">{% endif %}
<title>TripIt → Google Calendar</title>
<link rel="stylesheet" href="{{ url_for('static', filename='style.css') }}">
</head><body>
<header>
  <h1>TripIt → Google Calendar</h1>
  <form method="post" action="{{ url_for('refresh') }}">
    <input type="hidden" name="csrf" value="{{ csrf }}">
    <button {% if busy %}disabled{% endif %}>{% if busy %}Syncing…{% else %}Refresh all now{% endif %}</button>
  </form>
</header>
<p class="muted">Automatic sync every {{ interval }} minutes · next at {{ fmt(next_run) }}</p>
{% for f in feeds %}{% set s = status[f.id] %}
<section class="card {% if s.last_error %}bad{% elif s.last_success %}good{% endif %}">
  <div class="row">
    <h2>{{ f.name }}</h2>
    <form method="post" action="{{ url_for('refresh') }}">
      <input type="hidden" name="csrf" value="{{ csrf }}">
      <input type="hidden" name="feed" value="{{ f.id }}">
      <button class="small" {% if s.running or s.queued %}disabled{% endif %}>
        {% if s.running %}Syncing…{% elif s.queued %}Queued{% else %}Refresh{% endif %}</button>
    </form>
  </div>
  <dl>
    <dt>Last success</dt><dd>{{ fmt(s.last_success) }}</dd>
    <dt>Last run</dt><dd>{{ fmt(s.last_finished) }}{% if s.last_summary %} — {{ s.last_summary }}{% endif %}</dd>
    {% if s.last_error %}<dt>Error</dt><dd class="err">{{ s.last_error }}{% if s.consecutive_failures > 1 %} ({{ s.consecutive_failures }} in a row){% endif %}</dd>{% endif %}
  </dl>
  {% if s.warnings %}<details><summary>{{ s.warnings|length }} warning(s)</summary><ul>
    {% for w in s.warnings %}<li>{{ w }}</li>{% endfor %}</ul></details>{% endif %}
  {% if s.sharing %}
  <details {% if s.sharing.problems %}open{% endif %}>
    <summary>Who can see this calendar{% if s.sharing.problems %} — <span class="err">{{ s.sharing.problems }} issue(s)</span>{% endif %}</summary>
    {% if not s.sharing.available %}<p class="muted">{{ s.sharing.error }}</p>{% else %}
    <table><tr><th>Who</th><th>Access</th><th>Status</th></tr>
    {% for r in s.sharing.rows %}<tr><td>{{ r.who }}</td><td>{{ r.role }}</td>
      <td class="{% if r.status not in ['ok','owner','sync service'] %}err{% endif %}">{{ r.status }}</td></tr>{% endfor %}
    </table>{% endif %}
  </details>{% endif %}
</section>
{% endfor %}
</body></html>"""


def create_app(syncer: Syncer, *, username: str | None, password: str | None) -> Flask:
    app = Flask(__name__)
    csrf_token = secrets.token_urlsafe(32)
    tz = ZoneInfo(syncer.cfg.timezone)
    auth_enabled = password is not None

    def fmt(dt: datetime | None) -> str:
        return dt.astimezone(tz).strftime("%a %b %-d, %-I:%M %p") if dt else "—"

    def same_origin() -> bool:
        origin = request.headers.get("Origin") or request.headers.get("Referer")
        if not origin:  # non-browser clients (curl) send neither
            return True
        return urlsplit(origin).netloc == request.host

    @app.before_request
    def authenticate():
        if request.path == "/healthz" or request.path.startswith("/static/"):
            return None
        if not auth_enabled:
            return None
        a = request.authorization
        ok = (a is not None and a.type == "basic"
              and hmac.compare_digest((a.username or "").encode(), (username or "").encode())
              and hmac.compare_digest((a.password or "").encode(), password.encode()))
        if not ok:
            if a is not None:
                time.sleep(1)  # slow down guessing
            return Response("Authentication required", 401,
                            {"WWW-Authenticate": 'Basic realm="tripit-sync", charset="UTF-8"'})
        return None

    @app.after_request
    def security_headers(resp):
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/")
    def index():
        return render_template_string(
            PAGE, feeds=syncer.cfg.feeds, status=syncer.status, busy=syncer.busy(),
            interval=syncer.cfg.interval_minutes, next_run=syncer.next_run, csrf=csrf_token, fmt=fmt)

    @app.post("/refresh")
    def refresh():
        if not same_origin() or not hmac.compare_digest(request.form.get("csrf", ""), csrf_token):
            abort(403)
        feed = request.form.get("feed")
        syncer.request([feed] if feed else None)
        return redirect("/", code=303)

    @app.post("/api/refresh")
    def api_refresh():
        if not same_origin():
            abort(403)
        feed = request.args.get("feed")
        return jsonify(queued=syncer.request([feed] if feed else None)), 202

    @app.get("/api/status")
    def api_status():
        def iso(d):
            return d.isoformat() if d else None
        return jsonify(
            next_run=iso(syncer.next_run),
            feeds={fid: {"queued": s.queued, "running": s.running, "last_success": iso(s.last_success),
                         "last_finished": iso(s.last_finished), "summary": s.last_summary,
                         "error": s.last_error or None, "warnings": s.warnings,
                         "sharing_problems": (s.sharing or {}).get("problems")}
                   for fid, s in syncer.status.items()})

    @app.get("/healthz")
    def healthz():
        stale = time.monotonic() - syncer.heartbeat > syncer.cfg.interval_minutes * 60 * 2 + 600
        if not syncer.alive() or stale:
            return "worker not running", 503
        return "ok"

    return app
