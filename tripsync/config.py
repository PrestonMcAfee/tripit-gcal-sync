"""Configuration loading.

Secrets (TripIt feed URLs, UI password) are read from files or environment
variables, never logged, and kept out of dataclass reprs.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

FEED_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class ConfigError(ValueError):
    pass


@dataclass
class Sharing:
    readers: list[str] = field(default_factory=list)
    writers: list[str] = field(default_factory=list)
    enforce: bool = False


@dataclass
class Feed:
    id: str
    name: str
    calendar_id: str
    ics_url: str = field(repr=False)
    show_as: str = "busy"  # "busy" or "free"
    sharing: Sharing | None = None
    title_prefix: str = ""
    color_id: str | None = None  # Google event colorId "1".."11"
    label: str | None = None     # calendar label: name, "#rrggbb" or label id


# Google Calendar's fixed event palette.
EVENT_COLORS = {"lavender": "1", "sage": "2", "grape": "3", "flamingo": "4", "banana": "5",
                "tangerine": "6", "peacock": "7", "graphite": "8", "blueberry": "9",
                "basil": "10", "tomato": "11"}


def _color(value, fid: str) -> str | None:
    if value is None or value == "":
        return None
    v = str(value).strip().lower()
    if v in EVENT_COLORS:
        return EVENT_COLORS[v]
    if v in EVENT_COLORS.values():
        return v
    raise ConfigError(f"feed {fid!r}: color must be 1-11 or one of {', '.join(EVENT_COLORS)} "
                      f"(for other colors such as {v!r}, use label: instead)")


@dataclass
class Config:
    feeds: list[Feed]
    interval_minutes: int = 30
    timezone: str = "UTC"
    keep_past_events: bool = True
    fetch_timeout_seconds: int = 30
    max_feed_bytes: int = 10 * 1024 * 1024


def read_secret(name: str) -> str | None:
    """Return $NAME, or the contents of the file named by $NAME_FILE."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    val = os.environ.get(name)
    return val.strip() if val else None


def _feed_url(raw: dict, feed_id: str) -> str:
    if raw.get("ics_url_file"):
        url = Path(raw["ics_url_file"]).read_text(encoding="utf-8").strip()
    elif raw.get("ics_url_env"):
        url = read_secret(raw["ics_url_env"]) or ""
    elif raw.get("ics_url"):
        url = str(raw["ics_url"]).strip()
    else:
        raise ConfigError(f"feed {feed_id!r}: set ics_url_file, ics_url_env or ics_url")
    if not url:
        raise ConfigError(f"feed {feed_id!r}: feed URL is empty")
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    if not url.startswith("https://"):
        raise ConfigError(f"feed {feed_id!r}: feed URL must be https:// (or webcal://)")
    return url


def _emails(value, where: str) -> list[str]:
    out = []
    for e in value or []:
        e = str(e).strip().lower()
        if not EMAIL_RE.match(e):
            raise ConfigError(f"{where}: {e!r} is not an email address")
        out.append(e)
    return out


def load_config(path: str | os.PathLike) -> Config:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    feeds_raw = data.get("feeds") or []
    if not feeds_raw:
        raise ConfigError("config has no feeds")

    feeds: list[Feed] = []
    seen: set[str] = set()
    for raw in feeds_raw:
        fid = str(raw.get("id", "")).strip()
        if not FEED_ID_RE.match(fid):
            raise ConfigError(f"feed id {fid!r} must be 1-32 chars of a-z, 0-9, _ or -")
        if fid in seen:
            raise ConfigError(f"duplicate feed id {fid!r}")
        seen.add(fid)
        cal = str(raw.get("calendar_id", "")).strip()
        if not cal:
            raise ConfigError(f"feed {fid!r}: calendar_id is required")
        if cal == "primary":
            raise ConfigError(f"feed {fid!r}: use a dedicated calendar, not 'primary'")
        show_as = str(raw.get("show_as", "busy")).lower()
        if show_as not in ("busy", "free"):
            raise ConfigError(f"feed {fid!r}: show_as must be busy or free")
        sharing = None
        if raw.get("sharing") is not None:
            s = raw["sharing"] or {}
            sharing = Sharing(
                readers=_emails(s.get("readers"), f"feed {fid!r} sharing.readers"),
                writers=_emails(s.get("writers"), f"feed {fid!r} sharing.writers"),
                enforce=bool(s.get("enforce", False)),
            )
        feeds.append(Feed(
            id=fid,
            name=str(raw.get("name") or fid),
            calendar_id=cal,
            ics_url=_feed_url(raw, fid),
            show_as=show_as,
            sharing=sharing,
            title_prefix=str(raw.get("title_prefix") or ""),
            color_id=_color(raw.get("color"), fid),
            label=(str(raw["label"]).strip() or None) if raw.get("label") else None,
        ))
        if feeds[-1].label and feeds[-1].color_id:
            raise ConfigError(f"feed {fid!r}: set either color or label, not both")

    cfg = Config(
        feeds=feeds,
        interval_minutes=int(data.get("interval_minutes", 30)),
        timezone=str(data.get("timezone", os.environ.get("TZ") or "UTC")),
        keep_past_events=bool(data.get("keep_past_events", True)),
        fetch_timeout_seconds=int(data.get("fetch_timeout_seconds", 30)),
        max_feed_bytes=int(data.get("max_feed_bytes", 10 * 1024 * 1024)),
    )
    if cfg.interval_minutes < 5:
        raise ConfigError("interval_minutes must be at least 5")
    try:
        ZoneInfo(cfg.timezone)
    except Exception as e:
        raise ConfigError(f"unknown timezone {cfg.timezone!r}") from e
    return cfg
