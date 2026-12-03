# Spotify Listening History → Local SQLite Dashboard

A 100% free, local system that combines:

- **Live API polling** (`spotipy`) of your last 50 recently played tracks
- **Spotify Extended Streaming History** GDPR JSON exports
- One deduplicated **SQLite** table (`streams`) plus a small `media` table for cached artwork
- A clean **Streamlit** dashboard with stats and album covers/artist photos — running only on your machine

No paid API plan, no cloud database, no hardcoded secrets.

> **Correction to the original brief:** Spotify now rejects `http://localhost` and
> incomplete URIs such as `http://127.0.0`. Use the explicit loopback address
> **`http://127.0.0.1:8888/callback`** in `.env`, in the code defaults, and in the
> Spotify Developer Dashboard — an exact match is required.

---

## What you need to do from your end (checklist)

1. **Create a free Spotify app** at <https://developer.spotify.com/dashboard> → *Create app*.
   Copy the **Client ID** and **Client secret**, and add
   `http://127.0.0.1:8888/callback` under *Edit settings → Redirect URIs* → Save.
2. **Clone this repo and install dependencies** (Python 3.10+):
   ```bash
   git clone https://github.com/saim8488/spotipy.git
   cd spotipy
   python -m venv .venv
   # Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. **Authorize once**, in a normal terminal with a browser:
   ```bash
   python setup_auth.py
   ```
   It creates `.env` if needed, opens the browser for Spotify login, and caches the
   refresh token in `.cache`. Never commit either file.
4. **Choose a scheduler** so the 50-song API window never drops plays:
   - Recommended: **local** Task Scheduler / launchd / cron (see below), or
   - Free **GitHub Actions** cron (see below; keep the repo private if you care about privacy).
5. **Get your past history from Spotify** (Account → Privacy settings → Download your data):
   - For roughly **the last year**, request the basic data download and unzip the
     `StreamingHistory*.json` files into `data/`.
   - For **all time**, request **Extended streaming history** and unzip the
     `Streaming_History_Audio_*.json` files into `data/` (this can take days).
   Then run:
   ```bash
   python import_extended_history.py data --min-date 2020-01-01 --dry-run
   python import_extended_history.py data --min-date 2020-01-01
   ```
   Both JSON formats are supported; overlaps with the poller are deduplicated. Adjust
   `--min-date` to your account-creation year if Spotify included impossible old rows.
   Optionally backfill covers/photos for older rows with `python fetch_artwork.py`.
   For genre analytics, cache artist genres with `python fetch_genres.py --max-artists 200`.
   Until Spotify's API limit clears, copy `artist_genres.example.json` to
   `data/artist_genres.json` and fill in a few artists manually; the dashboard reads that
   override file too.
6. **View the dashboard**:
   ```bash
   streamlit run dashboard.py
   ```
   Open <http://localhost:8501>.

That's it. The code in this repo handles the rest. Everything below is detail and troubleshooting.

> **Want a hosted, friends-only version?** See [`HOSTED.md`](HOSTED.md) for the
> free Render + Supabase setup, per-user Spotify login, ZIP uploads, and the
> 5-account Development Mode limit. The local dashboard above stays unchanged.

---

## 1. Spotify Developer Dashboard (free)

1. Sign in at <https://developer.spotify.com/dashboard> and click **Create app**.
2. Name it anything (e.g. `local-history`) and accept the terms.
3. Open **Settings** → **Redirect URIs** → **Add URI**:
   ```
   http://127.0.0.1:8888/callback
   ```
   Click **Save**. Do **not** use `localhost`; Spotify stopped accepting it.
4. Copy **Client ID** and **Client secret** from the app page. Treat the secret like a password.

`setup_auth.py` asks for these values and writes `.env` for you:

```
SPOTIPY_CLIENT_ID=...
SPOTIPY_CLIENT_SECRET=...
SPOTIPY_REDIRECT_URI=http://127.0.0.1:8888/callback
```

You can also create `.env` yourself by copying `.env.example`. If a value is already set in
your shell environment, that value wins.

## 2. One-time authorization

```bash
python setup_auth.py
```

- Opens your browser, asks for Spotify login and consent (`user-read-recently-played`,
  `user-top-read`), then verifies the account with `GET /v1/me`.
- Saves the refresh token to `.cache` (spotipy refreshes access tokens automatically).
- Use `python setup_auth.py --force` to re-authorize from scratch (e.g. after revoking access).

Later scripts **never open a browser**. If the cache is missing, they exit with a clear message
telling you to run `setup_auth.py` once on a browser-capable machine.

## 3. Poll every 30 minutes

`poll_recent.py` calls `GET /v1/me/player/recently-played?limit=50`, normalizes each play to
UTC, and inserts it with `INSERT OR IGNORE`. Spotify's window only holds 50 items, so polling
every 30 minutes keeps gaps from happening.

Manual test:

```bash
python poll_recent.py
# Fetched 50 plays from the Spotify API.
# New plays inserted: 7
# Already stored (duplicates ignored): 43
```

### Windows — Task Scheduler (GUI)

1. `Win + R` → `taskschd.msc` → **Create Task** (not "Create Basic Task").
2. **General**: name it `Spotify History Poll`.
3. **Triggers** → **New** → Begin the task: *On a schedule* → *Daily* → under **Advanced
   settings** tick *Repeat task every:* `30 minutes`, *for a duration of:* `1 day` → OK.
4. **Actions** → **New** → *Start a program*:
   - Program/script: `E:\Study\Projects\personal\spotipy\.venv\Scripts\python.exe`
   - Add arguments: `E:\Study\Projects\personal\spotipy\poll_recent.py`
   - Start in: `E:\Study\Projects\personal\spotipy`
5. **Conditions**: untick *Start the task only if the computer is on AC power* for laptops.
6. **Settings**: tick *Run as soon as possible after a missed scheduled task*; leave
   *Do not start a new instance* selected. Click OK.

Equivalent PowerShell (run as Administrator, adjust the path):

```powershell
$dir = "E:\Study\Projects\personal\spotipy"
$py  = "$dir\.venv\Scripts\python.exe"
$a = New-ScheduledTaskAction -Execute $py -Argument "`"$dir\poll_recent.py`"" -WorkingDirectory $dir
$t = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
       -RepetitionInterval (New-TimeSpan -Minutes 30) `
       -RepetitionDuration (New-TimeSpan -Days 3650)
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
       -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName "Spotify History Poll" -Action $a -Trigger $t -Settings $s -Force
```

Verify with `Get-ScheduledTask -TaskName "Spotify History Poll" | Get-ScheduledTaskInfo`.

### macOS — launchd (recommended)

Create `~/Library/LaunchAgents/com.spotipy.poll.plist` (replace `YOU` and use absolute paths):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.spotipy.poll</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOU/spotipy/.venv/bin/python</string>
    <string>/Users/YOU/spotipy/poll_recent.py</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/YOU/spotipy</string>
  <key>StartInterval</key><integer>1800</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>/Users/YOU/spotipy/poll.log</string>
  <key>StandardErrorPath</key><string>/Users/YOU/spotipy/poll.err.log</string>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.spotipy.poll.plist
launchctl list | grep com.spotipy.poll
# stop: launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.spotipy.poll.plist
```

### macOS/Linux — cron alternative

```bash
crontab -e
# add this line (absolute paths required):
*/30 * * * * /Users/YOU/spotipy/.venv/bin/python /Users/YOU/spotipy/poll_recent.py >> /Users/YOU/spotipy/poll.log 2>&1
```

On macOS, grant cron/Terminal *Full Disk Access* in System Settings if it cannot read the repo.

### GitHub Actions (free cron, no machine required)

The workflow content is provided as `workflow.template.yml` in this repo and runs
`*/30 * * * *`. It caches **both** `spotify_history.db` and the refreshed `.cache` between runs,
so tokens keep rotating and the history keeps accumulating.

0. **Install the workflow file.** GitHub blocks command-line pushes of files under
   `.github/workflows/` unless the CLI token has the strict `workflow` scope, so the file is
   shipped as a template instead. In GitHub's web UI: **Add file → Create new file**, name it
   `.github/workflows/poll_recent.yml`, paste the entire contents of `workflow.template.yml`,
   and commit. (Alternatively, grant the scope with
   `gh auth refresh -h github.com -s workflow`, then
   `git mv workflow.template.yml .github/workflows/poll_recent.yml && git commit && git push`.)
1. In your repo: **Settings → Secrets and variables → Actions → New repository secret**:
   - `SPOTIPY_CLIENT_ID` — from the Spotify dashboard
   - `SPOTIPY_CLIENT_SECRET` — from the Spotify dashboard
   - `SPOTIPY_REDIRECT_URI` — `http://127.0.0.1:8888/callback`
   - `SPOTIPY_CACHE_JSON` — the **entire contents** of your local `.cache` file after
     `setup_auth.py` (one line of JSON). This is the bootstrap token; rotate it by
     re-running `setup_auth.py --force` and updating the secret if it ever expires.
2. **Actions** tab → enable workflows → select *Poll Spotify every 30 minutes* → *Run workflow*
   once to confirm it works.
3. Each run uploads a `spotify-history-db` artifact (7-day retention). Download it from the
   Actions UI or with `gh run download` if you want a local copy of the accumulated database.

Caveats:
- **Your repo is currently public.** The DB and token live in GitHub Actions *caches*, not in git
  history, but collaborators with write access can restore them. If your listening history is
  sensitive, **make the repo private** before enabling this.
- GitHub schedules are best-effort and may be delayed; scheduled workflows can be disabled after
  ~60 days with no repository activity (a commit or manual run re-enables them).
- The cache step writes a new entry every run and restores the newest previous one; GitHub evicts
  caches after inactivity, so keep the schedule alive.

## 4. Import Extended Streaming History

1. Go to <https://www.spotify.com/account/privacy/> → request **Extended streaming history**.
2. Spotify emails a ZIP, usually within a few days (~30 days at peak times).
3. Unzip it into the `data/` folder of this repo. You should see files like
   `Streaming_History_Audio_2020-2023_0.json`.
4. Run:
   ```bash
   python import_extended_history.py data
   ```

Options:

```bash
python import_extended_history.py data --exclude-skips        # drop plays < 30 s
python import_extended_history.py data --min-ms 30000         # choose the threshold
python import_extended_history.py data --min-date 2020-01-01  # drop bad pre-account rows
python import_extended_history.py data --keep-missing-uri     # keep podcasts/local files
python import_extended_history.py data --prefer-extended      # replace API durations with real ones
python import_extended_history.py data --dry-run              # parse only, no writes
```

- Rows with no `spotify_track_uri` are skipped by default. `--keep-missing-uri` keeps them with a
  deterministic synthetic key and `(unknown artist/track/album)` labels.
- `--min-date` drops impossible rows from Spotify's export (some exports contain a handful of
  timestamps from before the account existed). Use your account-creation year.
- `--prefer-extended` is useful when the poller already stored an overlapping play: Spotify's
  recently-played endpoint only gives `track.duration_ms`, while the GDPR export contains the
  **real** `ms_played`. This flag replaces those API durations without creating duplicates.
- Re-running the importer is always safe thanks to `INSERT OR IGNORE`.

### Remove unauthorised 2024-11-07/08 plays

The extended export contained a two-day block of pop/reggaeton/hip-hop/R&B/EDM plays from an
unauthorised login on 2024-11-07/08 UTC. Those artists never appear anywhere else in the history.
Remove them from the local database with:

```bash
python remove_hacked_history.py            # dry run: shows artists, rows, and minutes
python remove_hacked_history.py --apply    # consistent SQLite backup, then delete
```

Genuine metal plays from those two days (Death, Dawn, Dissection, Immortal, Opeth, Silent Planet)
are kept. The raw GDPR files in `data/` are never modified; only `spotify_history.db` is cleaned.

## 5. Dashboard

```bash
streamlit run dashboard.py
```

Open <http://localhost:8501> (Streamlit itself may use `localhost` — that's fine; only the
Spotify OAuth redirect requires `127.0.0.1`).

The dashboard provides:

- Total streams, total hours, total minutes, unique tracks
- Top **100 tracks** and **artists** by play count and total minutes; top **100 albums** with
  three views: a **balanced whole-album score** (plays 30%, time 40%, tracks heard 30% capped
  at 15, reduced by single-song dominance and skimmed tracks), **different tracks heard**
  (≥30 s), and total minutes. Albums are grouped by artist + album, and a **Top song %**
  column exposes single-song repetition.
- A **History explorer** tab with every track, artist, and album in the selected range as
  searchable/sortable tables: first and last heard, play counts, minutes, share of listening,
  active days/months, full plays vs quick skips, discovery/play/minute ranks, genres, top
  song/album, artwork, and CSV download. Spotify exports have no like/save timestamps, so the
  chronology columns are first/last heard rather than first liked.
- Date range selector **on the page**: Last 7 days, Last 30 days, Year-to-date,
  **Specific year** (dropdown, including next year), **Custom range** (two date pickers), and
  All time. Every range applies to all analytics; data also refreshes automatically every minute.
- Source filter (`api` / `extended_history`), timezone, DB path, and log size in a compact
  **More filters** expander below the date range
- A **Wrapped** tab with share donuts for artists/tracks, monthly listening trends, stacked
  artist timelines, new-vs-repeat discovery bars, a GitHub-style listening calendar,
  longest sessions, number-one track each month, and highlight cards (top artist/track/album,
  peak day, most active hour, longest session)
- A **Genres** tab with genre share donuts, genre leaderboards, weighted monthly genre evolution,
  genre variety/new-discovery trends, a genre-family spotlight (default: doom), an all-genres
  table, and a top-artist × genre heatmap. Minutes are split evenly
  across an artist's genres so totals still match your listening time.
- A **Deep cuts** tab with a listening-DNA radar, discovery curve, artist loyalty quadrant,
  track-repeat distribution, longest active streak, and a month-by-month fingerprint table
- Listening clock: streams by hour, by weekday, and a day × hour heatmap; minutes per day
  with a **clickable day drill-down** — click a point to see that day's totals, hourly graph,
  artist/track share donuts, a cumulative-minute timeline, top tracks/artists/albums,
  full stream log, and a CSV download
- An **Activity patterns** tab with average minutes per hour/day/week/month, a day/week/month/year
  timeline with a 7-day rolling average, busiest-period tables, and smooth weighted density
  curves for hour of day, day of week, day of month, month of year, and week of year, each
  splittable by weekday, month, or year (plus a grid of every combination)
- Recent stream log with album covers and artist photos, plus CSV download
- Artwork is cached locally in the `media` table from API responses; `fetch_artwork.py`
  backfills older/imported rows with a few extra read-only API calls

## Database schema

`spotify_history.db` contains one unified table:

```sql
CREATE TABLE streams (
    played_at    TEXT NOT NULL,          -- ISO-8601 UTC, second precision
    track_uri    TEXT NOT NULL,
    track_name   TEXT,
    artist_name  TEXT,
    album_name   TEXT,
    ms_played    INTEGER NOT NULL,
    source       TEXT NOT NULL CHECK (source IN ('api', 'extended_history')),
    PRIMARY KEY (played_at, track_uri)
);
```

Both sources are normalized to the same UTC timestamp format, so a play seen by the API and
later found in the GDPR export collapses into one row via `INSERT OR IGNORE`.

Image URLs are kept in a separate `media(kind, entity_key, image_url, updated_at)` table, and
Spotify artist genres in `artist_genres(artist_name, genres, source, updated_at)`, so the `streams`
schema above stays exactly as specified.

## Scripts

| Script | Purpose |
| --- | --- |
| `setup_auth.py` | Create `.env`, authorize once, cache refresh token |
| `poll_recent.py` | Fetch last 50 plays → `streams` (schedule every 30 min) |
| `fetch_current_tops.py` | Save ranked top track/artist snapshots to `data/tops/` |
| `import_extended_history.py` | Bulk-import GDPR JSON exports (basic last-year or extended all-time) |
| `fetch_artwork.py` | Backfill cached covers/photos for older rows |
| `fetch_genres.py` | Cache Spotify artist genres for the Genres tab (never called by the dashboard) |
| `remove_hacked_history.py` | One-off cleanup for the unauthorised 2024-11-07/08 plays (dry-run by default; backs up before deleting) |
| `dashboard.py` | Local Streamlit stats app |
| `workflow.template.yml` | Copy to `.github/workflows/poll_recent.yml` to enable free cron |
| `spotify_history/` | Shared config, DB layer, retry/time helpers |

```bash
python fetch_current_tops.py --limit 20
python fetch_genres.py --dry-run
python fetch_genres.py --max-artists 200
```

For manual genre overrides, copy `artist_genres.example.json` to `data/artist_genres.json` and
edit it (a JSON object of `"Artist": ["genre", ...]`). Cached Spotify results win over manual
overrides; empty Spotify results never erase a manual entry.

## Static site (GitHub Pages)

`docs/` holds the public site: the project overview, a walkthrough for requesting the
Spotify extended export, and the privacy notes. It is plain HTML, CSS, and a few lines of
JavaScript — no build step, no framework, no external fonts or trackers. `.nojekyll` stops
GitHub from running Jekyll, and every link is relative so the site works under the
project subpath `https://<user>.github.io/spotipy/`.

Enable it once:

1. Repository **Settings → Pages**.
2. Under **Source**, choose **Deploy from a branch**.
3. Set **Branch** to `main` and **Folder** to `/docs`, then **Save**.
4. Wait a minute for the first deployment. The URL appears at the top of the Pages settings.

No GitHub Actions workflow is involved, so the OAuth `workflow` scope is not needed.

Preview locally:

```bash
python -m http.server 8000 --directory docs
# then open http://localhost:8000
```

Notes:

- The site is static on purpose. It cannot run Python, OAuth, uploads, or a database; those
  belong to the planned hosted app, not GitHub Pages.
- GitHub Pages on the free plan serves public repositories. Keep any real user data out of
  `docs/` — it is published verbatim.
- The three pages share the same header and footer markup, so update navigation links in all
  of them together. Refresh the date on `docs/privacy.html` when its content changes.

## Troubleshooting

- **"No usable Spotify token"** — run `python setup_auth.py` on the machine that will run the scripts.
- **`Redirect URI not secure` / `INVALID_CLIENT`** — use exactly `http://127.0.0.1:8888/callback`
  in `.env` **and** in the Spotify app settings. `localhost` is rejected.
- **"Could not refresh the cached token"** — the refresh token was revoked or expired; re-run
  `python setup_auth.py --force` (and update `SPOTIPY_CACHE_JSON` if using Actions).
- **HTTP 429 / temporary 5xx** — scripts back off automatically and honour `Retry-After`.
- **Genre tab says no genres are cached** — run `fetch_genres.py` once the Spotify limit clears, or
  add manual entries to `data/artist_genres.json`. The dashboard never calls Spotify.
- **No rows in dashboard** — check the on-page date range and **More filters** source/DB path; run
  `python poll_recent.py` or the importer first. If only recent plays appear, import your
  Extended Streaming History — the API only exposes a rolling 50-item window.
- **Zero listening minutes for API rows** — expected: the API exposes track duration, not actual
  play time. The GDPR import (optionally with `--prefer-extended`) supplies real durations.
- **Windows timezone names** — `tzdata` is included in `requirements.txt` so IANA names work.

## Privacy

`.env`, `.cache`, `*.db`, and `data/*` are gitignored. Never commit credentials, tokens, the
database, or your raw streaming history. This project sends requests only to Spotify's official
API; the dashboard and aggregation run entirely on your computer.
