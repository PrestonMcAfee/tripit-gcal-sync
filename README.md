# tripit-gcal-sync

A small, self-hosted Docker service that copies one or more **TripIt** calendar feeds into **Google Calendar** every 30 minutes, with a **Refresh now** button for when you've just booked something.

## Why

Google Calendar can subscribe to TripIt's iCal feed ("Other calendars → From URL"), but Google decides when to re-fetch it, and that can take up to a day. The old workaround was to change the URL slightly (add or drop `www.`) so Google treated it as a new feed. [GAS-ICS-Sync](https://github.com/derekantrican/GAS-ICS-Sync) fixed this properly with Google Apps Script, and served well for years.

This project does the same job as a small self-hosted service:

* **Fetches the feeds itself.** Changes appear within one sync (30 minutes by default), or immediately if you press the button.
* **Multiple feeds.** Each person's TripIt feed can go to its own calendar, or several can share one calendar, with a title prefix and color for each feed.
* **Simple on purpose.** TripIt feeds don't use recurring events (RRULE), so they're skipped. Time zones are handed to Google rather than handled by a bundled time zone database. There's no merging of unrelated calendars.
* **Built to keep the TripIt URL private.** Anyone who has your TripIt feed URL can read your whole itinerary. Here the URL stays on your server. Family members see an ordinary Google Calendar shared with their Google accounts, and no scripts run in anyone's Google account.

## How it works

```
TripIt feed (private URL) ──► tripit-gcal-sync (Docker) ──► Google Calendar API ──► calendar shared with family
       │                                 │
       │ fetched every 30 min            └─ web page: status + Refresh buttons
       │ or on demand
```

* **Creates, updates and deletes events:** it creates new events, and updates existing ones only when they've changed. It deletes future events that have disappeared from the feed.
* **Only touches its own events.** Each event it writes carries a private `tgs_src=<feed id>` tag, and it never edits or deletes anything without that tag, so it can share a calendar with ordinary events.
* **Safety guards:**
  * If a feed fails to download or comes back empty, nothing is deleted.
  * Past trips stay in the calendar after TripIt drops them from the feed. Set `keep_past_events` to change this.

## Choosing a layout

**A. One shared family calendar (recommended).** Create a Google account the whole family can see, such as `ourfamily@gmail.com`, or use one you already have. Every feed writes into that account's main calendar, with a `title_prefix` such as `Me:` or `Partner:` to tell whose trip it is.

* Anyone who can already see the family calendar sees the trips automatically. There's nothing new to share.
* **Colors:** per-event `color` settings showed up for the family account itself, but people viewing the calendar through sharing saw every event in the color they'd chosen for the whole calendar. Use the title prefixes to tell trips apart.

**B. A dedicated calendar for each feed.** Each feed gets its own Google calendar, which you share with the people who should see it.

* Each viewer can show, hide and color each person's trips separately.
* You have to share each calendar with each person once. The sync can check or enforce who has access (`sharing:` in the config).

Google Calendar shares one calendar at a time. If you create extra calendars inside the family account, people who can see the family account's *main* calendar won't automatically see the new ones.

## Setup

You'll need a machine that runs Docker all the time (a home server, NAS, etc.), about 20 minutes, and access to the Google account that owns the target calendar.

### 1. Create a Google Cloud project and service account

The sync signs in to Google as a **service account**, a robot identity that has access only to the calendars you share with it.

1. Go to **[console.cloud.google.com/projectcreate](https://console.cloud.google.com/projectcreate)** and create a project, e.g. `tripit-sync`. If the console opens inside some other project, use the **project picker** at the top left → **New project**. Use a project of its own, separate from other things such as Home Assistant.
2. Make sure the new project is selected in the top bar. Then open **APIs & Services → Library**, search for **Google Calendar API**, and click **Enable**.
3. Go to **IAM & Admin → Service Accounts → Create service account**. Name it `tripit-sync` and skip the optional role steps, since it needs no roles.
4. Click the new service account, open the **Keys** tab, choose **Add key → Create new key → JSON**, and click **Create**. Save the downloaded file as `secrets/google-service-account.json`. This is the only copy Google gives you.
5. Copy the service account's email address (`tripit-sync@<project>.iam.gserviceaccount.com`).

If **Create new key** is blocked by an organization policy, the project was created under a Google Workspace organization. A personal Gmail account doesn't have that restriction.

### 2. Give the service account access to the calendar

In Google Calendar on the web, signed in as the calendar's owner:

1. Go to **Settings → Settings for my calendars** and choose the calendar. That's the account's main calendar for layout A, or a calendar you created for layout B.
2. Under **Share with specific people or groups**, add the service account's email with **Make changes to events**.
   * Choose **Make changes and manage sharing** only if you want the sharing check described below.
3. Note the **Calendar ID**:
   * For layout A, it's the account's email address.
   * For layout B, it's under *Integrate calendar* and looks like `…@group.calendar.google.com`.

### 3. Get the TripIt feed URLs

In TripIt, go to **Settings → Calendar Feed**, turn on the feed, and copy the private URL. Both `webcal://` and `https://` work. Each traveler does this in their own TripIt account.

### 4. Configure

```bash
git clone https://github.com/PrestonMcAfee/tripit-gcal-sync.git
cd tripit-gcal-sync
cp config.example.yaml config.yaml                # then edit calendar IDs, names, prefixes, colors
printf '%s' 'https://www.tripit.com/feed/ical/private/…/tripit.ics' > secrets/tripit_url_me
printf '%s' 'https://www.tripit.com/feed/ical/private/…/tripit.ics' > secrets/tripit_url_partner
openssl rand -base64 18 > secrets/ui_password     # web UI password (user: admin)
chmod 700 secrets && chmod 644 secrets/*          # the container's user (uid 10001) must be able to read them
```

`docker-compose.yml` lists one secret per feed. If you add or rename feeds, update its `secrets:` sections to match.

### 5. Run

```bash
docker compose up -d --build
docker compose logs -f
```

Open **http://127.0.0.1:8080** on the Docker machine and sign in as `admin` with the password from `secrets/ui_password`. Each feed shows its last sync, how many events were created, updated or deleted, and any errors.

If port 8080 is already taken, change only the left-hand number in `docker-compose.yml`, e.g. `"127.0.0.1:8090:8080"`.

### 6. Retire the old setup

* **GAS-ICS-Sync:** the script lives in Google Apps Script, not Google Cloud. Go to **[script.google.com](https://script.google.com)**, open the project in whichever account set it up, click the **Triggers** (alarm clock) icon, and delete the time-based trigger. Then delete the events or calendar it created.
* **Old subscriptions:** remove any **From URL** subscriptions to the TripIt feed from everyone's Google Calendar.
* **Spread-around URL:** if the TripIt URL has been passed around, consider resetting it in TripIt if your account offers that. Then update the secret file and run `docker compose restart`.

## Configuration reference

| Key | Default | Meaning |
|---|---|---|
| `interval_minutes` | `30` | Background sync interval (minimum 5) |
| `timezone` | `$TZ` or UTC | Display time zone, and the zone used for "floating" times in a feed |
| `keep_past_events` | `true` | Don't delete events that have already ended when they leave the feed |
| `feeds[].id` | | Permanent key (`a-z 0-9 _ -`). Changing it re-creates that feed's events. |
| `feeds[].name` | id | Label in the web UI |
| `feeds[].ics_url_file` | | File holding the feed URL (or `ics_url_env`, or `ics_url` inline, which isn't recommended) |
| `feeds[].calendar_id` | | Target Google calendar (`primary` is refused; use the email or the group calendar ID) |
| `feeds[].title_prefix` | `""` | Text added before every event title, e.g. `"Me: "` |
| `feeds[].color` | none | Event color: `lavender sage grape flamingo banana tangerine peacock graphite blueberry basil tomato` or `1`–`11` |
| `feeds[].label` | none | Any color, via a Google Calendar *label* defined on the target calendar: its name (e.g. `Radicchio`), its hex color (`"#ad1457"`) or its id. Use instead of `color`. See below. |
| `feeds[].show_as` | `busy` | `free` makes trip events not block availability |
| `feeds[].sharing` | none | Layout B: `readers`, `writers`, `enforce` (see below) |

`color` uses Google's original 11 event colors. For any other color, use `label:`.

### Labels: any color, including Radicchio

Since mid-2026, Google Calendar supports more event colors, and the API calls them **labels**. Each label is defined on a particular calendar, and the calendar's owner has to create it. The service account isn't the owner, so it uses labels that already exist and doesn't create them.

1. Signed in as the calendar's owner, open any event on that calendar in Google Calendar on the web and give it the color you want, e.g. *Radicchio*, or a custom color from the **+** picker.
2. List the labels the sync can see:
   ```bash
   docker exec tripit-sync python -m tripsync.labels
   ```
   This prints the labels defined on each configured calendar (name, color, id), and which labels recent events use, including the one you just colored.
3. In `config.yaml`, set the feed's `label:` to one of the following, remove `color:`, and run `docker compose restart`:
   * the color's name, e.g. `label: Radicchio`
   * its hex code, in quotes so YAML doesn't treat `#` as a comment, e.g. `label: "#ad1457"`
   * its id

Google's 24 standard colors are stored as **unnamed** labels on every calendar, so the sync recognizes them by name through their hex codes: Tomato, Flamingo, Tangerine, Banana, Sage, Basil, Peacock, Blueberry, Lavender, Grape, Graphite, Radicchio, Cherry Blossom, Pumpkin, Mango, Citron, Avocado, Pistachio, Eucalyptus, Cobalt, Wisteria, Amethyst, Birch and Cocoa. A custom color you add with the **+** picker can be used by its own name, its hex code or its id.

If the label can't be found, the feed's card on the status page says so and lists the labels the calendar has. In that case the feed's events aren't changed.

As with `color`, label colors are shown to the calendar's owner and to people who can edit the calendar. People with view-only access see the color they chose for the calendar as a whole.

Config changes take effect after `docker compose restart`. When a prefix or color changes, every event is updated once on the next sync.

### Sharing check (layout B)

If the service account has **Make changes and manage sharing**, the web page lists everyone who can see each calendar. It flags:

* public or domain-wide sharing
* people you listed who are missing
* people who aren't in your config

With `enforce: true`, it fixes these: it adds missing people (Google emails them an invitation), corrects their roles, and removes anyone not listed. It never removes the owner or the service account. Don't use `enforce` on a family account's main calendar.

## Using it

* **Web page:** shows the status of each feed, with **Refresh all now** and a **Refresh** button per feed.
* **Scripting:**
  ```bash
  curl -u admin:"$(cat secrets/ui_password)" -X POST http://127.0.0.1:8080/api/refresh            # all feeds
  curl -u admin:"$(cat secrets/ui_password)" -X POST 'http://127.0.0.1:8080/api/refresh?feed=me'
  curl -u admin:"$(cat secrets/ui_password)" http://127.0.0.1:8080/api/status
  ```
* **Health check:** `/healthz` needs no login, and Docker's health check uses it.

### Reaching the button from another device

The port is bound to `127.0.0.1`, so the page only loads on the Docker machine itself. To reach it from elsewhere, you can use any of these:

* **Tailscale:** `tailscale serve 8080`.
* **A reverse proxy with TLS,** such as Caddy, nginx or a Cloudflare Tunnel. If the proxy handles login itself (Cloudflare Access, Authelia…), set `UI_AUTH=none` and remove `UI_PASSWORD_FILE`.
* **An SSH tunnel:** `ssh -L 8080:127.0.0.1:8080 you@server`, then browse to `http://127.0.0.1:8080` on your laptop.
* **Your home network only:** change the port line to `"8080:8080"` and browse to `http://<server-ip>:8080`. The password then travels unencrypted on your network. Don't forward this port on your router.

## Troubleshooting

**`docker ps` shows `Restarting (2)`.** The service stopped because of a setup problem. Run `docker logs tripit-sync --tail 20`; the last line says what's wrong.

| Log says | Fix |
|---|---|
| `config: …` | Make sure `config.yaml` exists, the calendar IDs are filled in, and the secret files aren't empty |
| `cannot load service account key … Permission denied` | `chmod 644 secrets/*` |
| `cannot load service account key … No such file` | The key must be `secrets/google-service-account.json` |
| `Set UI_PASSWORD_FILE` / `at least 12 characters` | `openssl rand -base64 18 > secrets/ui_password` |
| `feed URL must be https://` | The secret file should hold only the URL |

**"This site can't be reached."** Either the container isn't running (see above), or you're browsing from a different machine than the one running Docker. `127.0.0.1` always means "this computer".

**The sync says "N unchanged" but I don't see the events.** The events exist, so the calendar isn't being displayed.

* **On the web:** tick the calendar in the left sidebar under *My calendars* or *Other calendars*.
* **On a phone:** turn the calendar on in the app's settings.
* **Still not sure:** search Google Calendar for a trip's city, or jump to a date you know has a trip.

**`Google API error HTTP 403/404`.** The calendar hasn't been shared with the service account, or the `calendar_id` is wrong.

**Feed errors such as `HTTP 401/404`.** The TripIt URL is wrong or was reset. Error messages never include the URL, so you can paste logs safely.

## Security notes

* **Secrets are files, not settings.** Feed URLs, the service account key and the UI password are Docker secrets. None of them is in `config.yaml` or in environment variables.
* **Feed URLs never appear in the UI or the logs.** Download errors are reworded so the URL isn't in them, even with debug logging on.
* **Web UI protection:**
  * Basic auth is required, and the service won't start without a password of at least 12 characters.
  * Buttons need a CSRF token and a same-origin check.
  * The page sets a strict Content-Security-Policy and uses no JavaScript.
* **Container hardening:**
  * Runs as a non-root user with a read-only root filesystem.
  * All Linux capabilities are dropped, `no-new-privileges` is set, and memory and PID counts are limited.
* **What a leaked key exposes.** The service account can only reach calendars you've shared with it. In layout A that includes the family calendar, so whoever had the key could edit any family event, not just trips. Keep `secrets/` private. If that's too much access, use layout B.

## Limitations

* **One-way sync.** Edits made in Google Calendar to synced events are overwritten when TripIt changes that event.
* **No recurring events.** RRULE/RDATE/RECURRENCE-ID events are skipped with a warning. TripIt doesn't publish them.
* **In-memory status.** The status page resets when the container restarts. The events themselves are always in Google Calendar.

## Development

```bash
pip install -r requirements.txt pytest
pytest -q
```

The tests run against an in-memory fake of the Calendar API. They cover:

* parsing (date, UTC, TZID and floating times; RRULE skipping)
* create, update and delete, and that re-running changes nothing
* keeping past events, and restoring an event that was deleted earlier
* the empty-feed guard
* feeds that share a calendar alongside unrelated events
* prefixes, colors and labels
* the sharing check and enforcement
* scrubbing the URL from error messages
* web auth and CSRF

CI also builds the Docker image.

## Credits

Inspired by [GAS-ICS-Sync](https://github.com/derekantrican/GAS-ICS-Sync) by Derek Antrican and contributors.

## License

MIT. See [LICENSE](LICENSE).
