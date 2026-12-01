# Hosted, friends-only app

This is the optional hosted version of the local dashboard: a small Streamlit app
that lets a few people link their own Spotify account, upload their Extended
Streaming History, and view a shared codebase with per-user data.

It is designed for the free tiers of **Render** (web service) and **Supabase**
(Postgres). Nothing here is required for the local dashboard.

> **Before you start:** a **private repo is recommended** but not required by
> Spotify or Render. The app never stores Spotify passwords, but it does store
> listening history and encrypted refresh tokens, so keep the repo private if you
> would rather not expose your code and config templates.

## What runs where

| Piece | Free option | Notes |
| --- | --- | --- |
| Web app | Render free web service | Sleeps after inactivity; the first load is slow. |
| Database | Supabase free Postgres | Keep `?sslmode=require` in the URL. |
| Login | Spotify Authorization Code + PKCE | Development Mode allows the owner plus 4 users (5 total). |
| Uploads | In-app ZIP upload | 300 MB cap; Spotify exports are usually much smaller. |

The app creates its tables on first start. No migration tool or SQL console is
needed for the schema.

> **Spotify Premium is required to create the app.** Spotify Development Mode now
> requires the app owner to have an active Premium subscription. Free Spotify
> accounts cannot create or keep a Development Mode app. The friends who log in do
> not need Premium unless Spotify changes that policy.

## 1. Create the Spotify app

1. Open <https://developer.spotify.com/dashboard> and choose **Create app**.
2. Name it anything (for example `friends-listening`).
3. Add the redirect URI for the URL you will deploy to:
   ```
   https://<your-service>.onrender.com
   ```
   Add the local one too if you want to test locally:
   ```
   http://127.0.0.1:8501
   ```
4. Copy the **Client ID** and **Client secret**.
5. Under the app's **User Management** (or **Users and access**), add the Spotify
   accounts that are allowed to log in. Spotify Development Mode allows the owner
   plus **4 additional users**; extra accounts get an error at login.

The redirect URI must match `SPOTIFY_REDIRECT_URI` exactly, including `https` and
any trailing slash. Use the **app root**, not a `/callback` path: Streamlit loads
its runtime from `_stcore/` relative to the page, so a subpath such as `/callback`
returns a blank page. `localhost` is not accepted by Spotify; use `127.0.0.1` for
local tests.

> **Quota rules to plan around:** the app owner needs active Premium, and each
> Development Mode app allows **5 authenticated users**. A developer account may
> hold up to **25 Client IDs**, but they share one account-level rate limit and one
> set of user allowlists per app. Creating extra Spotify apps does **not** raise the
> per-app user cap or give you more API quota.

## 2. Create the Supabase database

1. Create a project at <https://supabase.com>.
2. Go to **Project Settings → Database → Connection string** and choose the
   **Session pooler** connection string.
3. Keep `?sslmode=require` at the end. It looks like:
   ```
   postgresql://postgres.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require
   ```

The free database is enough for several years of listening history for a handful
of people, but do not treat it as unlimited storage.

## 3. Generate the two secrets

Run these once and keep the output somewhere safe:

```bash
python -c "from hosted.crypto import TokenCipher; print(TokenCipher.generate_key())"
python -c "import secrets; print(secrets.token_hex(32))"
```

- The first is `TOKEN_ENCRYPTION_KEY` (Fernet). Rotating it forces every user to
  reconnect Spotify, because stored refresh tokens can no longer be decrypted.
- The second is `SESSION_SECRET` (at least 32 characters). Rotating it logs
  everyone out.

## 4. Configure the environment

Copy the template:

```bash
cp .env.hosted.example .env.hosted
```

Fill in every value. The app reads `.env.hosted` for local runs and reads real
environment variables on a host; set the same keys in the Render dashboard.

| Variable | Value |
| --- | --- |
| `DATABASE_URL` | Supabase session-pooler URL with `?sslmode=require`. |
| `SPOTIFY_CLIENT_ID` | From the Spotify app. |
| `SPOTIFY_CLIENT_SECRET` | From the Spotify app. |
| `SPOTIFY_REDIRECT_URI` | `https://<your-service>.onrender.com` (app root, no path). |
| `TOKEN_ENCRYPTION_KEY` | The Fernet key from step 3. |
| `SESSION_SECRET` | The random 32+ character string from step 3. |
| `COOKIE_SECURE` | `1` on HTTPS. It defaults to `1` for any non-loopback URL. |
| `SESSION_TTL_SECONDS` | Optional; defaults to 30 days. |

`.env.hosted` is gitignored. Never commit it.

## 5. Run it locally (optional smoke test)

Install the hosted dependencies:

```bash
pip install -r requirements-hosted.txt
```

For a local run, use a SQLite database and a loopback redirect. In
`.env.hosted`:

```dotenv
DATABASE_URL=sqlite:///hosted-local.db
SPOTIFY_REDIRECT_URI=http://127.0.0.1:8501
COOKIE_SECURE=0
```

Then start Streamlit:

```bash
streamlit run hosted_app.py --server.port 8501
```

Open <http://127.0.0.1:8501>, link Spotify, and upload a small test export. The
`hosted-local.db` file is created automatically and is gitignored by the `*.db`
rule.

## 6. Deploy to Render

### Option A: Blueprint (recommended)

The repo includes `render.yaml`. In Render:

1. Choose **New → Blueprint** and connect this repository.
2. Render reads `render.yaml` and creates the web service.
3. Add the environment variables from step 4 in the service's **Environment**
   tab. The blueprint deliberately does not contain secret values.
4. Deploy.

### Option B: Manual web service

1. **New → Web Service**, connect the repo.
2. Runtime: **Python**.
3. Build command:
   ```bash
   pip install -r requirements-hosted.txt
   ```
4. Start command:
   ```bash
   streamlit run hosted_app.py --server.port $PORT --server.address 0.0.0.0
   ```
5. Add the environment variables from step 4.
6. Deploy.

After the first deploy, copy the public URL into the Spotify app's redirect URI
and into `SPOTIFY_REDIRECT_URI`, then redeploy if needed.

The service is healthy when `https://<your-service>.onrender.com/_stcore/health`
returns `ok`. `render.yaml` sets this as the Render health check, so a broken
deploy is marked unhealthy instead of staying live.

### Deployment checklist

1. Spotify app created, owner has Premium, redirect URI added exactly.
2. Supabase project created; session-pooler URL includes `?sslmode=require`.
3. `TOKEN_ENCRYPTION_KEY` and `SESSION_SECRET` generated and stored safely.
4. Render service created from `render.yaml` (or manually) with every env var set.
5. Health check at `/_stcore/health` returns `ok`.
6. Public URL copied back into Spotify and `SPOTIFY_REDIRECT_URI`.
7. Owner logs in, imports or migrates history, and confirms the Overview tab.
8. Friends added to the Spotify app allowlist and sent the URL.

## 7. Migrate your existing local history (optional)

If you already have `spotify_history.db` from the local tracker, you can copy it
into your hosted account instead of waiting for a new export.

1. Log in to the hosted app once so your user row exists.
2. Open the **Account** tab and note your Spotify user id.
3. Run:
   ```bash
   python -m hosted.migrate --env-file .env.hosted --spotify-user-id <your-id> --dry-run
   python -m hosted.migrate --env-file .env.hosted --spotify-user-id <your-id>
   ```

The migration is idempotent: re-running it ignores duplicates and only upgrades
API rows when a real export duration exists. It records an import job so the
history is visible in the app.

## 8. Invite friends

1. Make sure the repo and the Render service are private/limited as appropriate.
2. Add each friend's Spotify account to the Spotify app's user allowlist.
3. Send them the app URL. They log in with Spotify and upload their own export.

They only see their own streams. Shared track metadata (names, artists, albums)
is stored once, but it is not attached to another user's view.

## Data and privacy notes

- Stored per user: Spotify id, display name, email if Spotify returns it, avatar
  URL, an encrypted refresh token, uploaded streams, and an import log.
- The refresh token is encrypted with `TOKEN_ENCRYPTION_KEY` and is never shown in
  the UI or sent to other users.
- Session cookies are signed with `SESSION_SECRET` and contain only a user id and
  expiry; they do not contain Spotify tokens.
- **Account → Delete everything** removes the profile, token, streams, and import
  log for that user. Shared track metadata without a user link remains.
- The app calls Spotify only to refresh tokens, read the last 50 plays, and read
  the profile. Uploaded history comes from the ZIP the user provides.

## Free-tier caveats

- **Render free tier** gives roughly 512 MB RAM and 0.1 CPU, sleeps a service
  after 15 minutes idle, and wakes in about a minute. It includes 750
  instance-hours and 5 GB of bandwidth per month. Recent-play sync only runs while
  someone has the app open; imported history is unaffected.
- **Spotify's 50-item window** means a busy account can lose plays between
  sessions. Uploading a fresh Extended Streaming History fills the gaps.
- **Spotify Development Mode** requires the app owner to have Premium and allows 5
  authenticated users per app. A developer account can hold up to 25 Client IDs,
  but they share one account-level quota; extra apps do not add users or quota.
- **Uploads** are capped at 300 MB in `.streamlit/config.toml` and 512 MB in the
  importer. Re-compressing a Spotify ZIP can make it larger, so upload the
  original file.
- **Supabase free Postgres** has storage and connection limits, and free projects
  pause after about a week without activity. Data is retained; restore the project
  from the Supabase dashboard if the app cannot connect after a quiet spell. The
  normalized schema stores each track once, which keeps storage small for a
  friends group.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `Missing required environment variables` | Set the variables on the host, or fill `.env.hosted` for a local run. |
| Spotify says `INVALID_CLIENT` or redirect mismatch | The Spotify dashboard URI and `SPOTIFY_REDIRECT_URI` must match exactly. |
| After Spotify login the page is blank | Use the app root URL, not `/callback`; Streamlit cannot serve its runtime from a subpath. |
| Login works but the app logs you out immediately | Set `COOKIE_SECURE=0` only for local HTTP; use `1` on HTTPS. |
| `could not be read. Link Spotify again` | `TOKEN_ENCRYPTION_KEY` changed. Link Spotify again to store a new token. |
| A friend cannot log in | Add their account to the Spotify app's user allowlist (5-user cap). |
| Spotify dashboard refuses to create the app | The app owner needs active Premium for Development Mode. |
| Import says no history found | Upload the original Spotify ZIP, not a re-zipped folder of unrelated files. |
| Database connection errors | Use the Supabase **Session pooler** URL and keep `?sslmode=require`. |
