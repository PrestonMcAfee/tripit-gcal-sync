"""Entry point: python -m tripsync"""
from __future__ import annotations

import logging
import os
import signal
import sys


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # urllib3 logs full request paths at DEBUG, which would leak TripIt's private feed token.
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)
    log = logging.getLogger("tripsync")

    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from waitress import serve

    from .config import ConfigError, load_config, read_secret
    from .sync import Syncer
    from .web import create_app

    try:
        cfg = load_config(os.environ.get("CONFIG_PATH", "/app/config.yaml"))
    except (ConfigError, OSError) as e:
        log.error("config: %s", e)
        return 2

    username = os.environ.get("UI_USERNAME", "admin")
    password = read_secret("UI_PASSWORD")
    if not password:
        if os.environ.get("UI_AUTH", "").lower() != "none":
            log.error("Set UI_PASSWORD_FILE (or UI_PASSWORD). To rely on a reverse proxy for auth "
                      "instead, set UI_AUTH=none explicitly.")
            return 2
        log.warning("Web UI authentication is DISABLED (UI_AUTH=none)")
        password = None
    elif len(password) < 12:
        log.error("UI password must be at least 12 characters")
        return 2

    cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "/run/secrets/google_service_account")
    try:
        creds = service_account.Credentials.from_service_account_file(
            cred_path, scopes=["https://www.googleapis.com/auth/calendar"])
    except (OSError, ValueError) as e:
        log.error("cannot load service account key from %s: %s", cred_path, e)
        return 2
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)

    syncer = Syncer(cfg, service, creds.service_account_email,
                    audit=os.environ.get("SHARING_AUDIT", "1") != "0")
    syncer.start()
    log.info("syncing %d feed(s) every %d min as %s", len(cfg.feeds), cfg.interval_minutes,
             creds.service_account_email)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    app = create_app(syncer, username=username, password=password)
    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threads=4, ident=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
