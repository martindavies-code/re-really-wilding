# Re-Really Wilding

A multi-user human-in-the-loop pipeline for turning classic 1980s/90s UK TV clips into reaction GIFs, hosted entirely on GitHub with no external servers.

- **Frontend:** static SPA in `site/`, deployed to GitHub Pages.
- **Auth:** Google sign-in through a small Cloudflare Worker gateway (section 3a), limited to two approved email addresses. Visitors never hold a GitHub token. If no gateway is configured, the page falls back to each person pasting their own fine-grained GitHub PAT (section 3).
- **State and media:** orphan branch `data` holding `state.json`, `media/clip_<id>.gif` and temporary `raw/clip_<id>.mp4`.
- **Compute:** GitHub Actions (`hunt`, `render`, `publish`) triggered from the page through the `workflow_dispatch` REST API. They run Python, `yt-dlp`, Gemini (`gemini-4-hydrogen` by default), FFmpeg and GIPHY uploads.

State changes made in the browser (approve, reject, tag edits) are single commits to `state.json` on `data`, protected by GitHub's file `sha` check. If a workflow's push loses a race with a browser edit, it three-way merges `state.json` (`rrw merge-state`) and retries; it never force-pushes.

## 1. Enable GitHub Pages

Push this repository to GitHub, then **Settings → Pages → Build and deployment → Source: GitHub Actions**. The `Deploy Pages` workflow publishes `site/` on every push to `main` that touches `site/**` (or run it manually from the Actions tab). The site lives at `https://<owner>.github.io/<repo>/`.

## 2. Add repository secrets

**Settings → Secrets and variables → Actions → New repository secret:**

| Secret | Needed for |
|---|---|
| `YOUTUBE_API_KEY` | keyword search (optional for pasted URLs) |
| `GEMINI_API_KEY` | transcript triage and clip selection |
| `GIPHY_API_KEY` | optional, live GIPHY uploads |
| `YOUTUBE_COOKIES_B64` | optional, base64 Netscape `cookies.txt` to get past YouTube bot checks |
| `GIPHY_USERNAME` | optional, only with an approved GIPHY production key |

Optional repository **variables** (or secrets) `GEMINI_MODEL` (default `gemini-4-hydrogen`) and `GEMINI_THINKING_LEVEL` (`low`, `medium`, `high` or `xhigh`; default `medium`, never `minimal`).

The `data` branch is created automatically by the first Hunt/Render/Publish run, or by the **Bootstrap data Branch** button in the SPA.

## 3. Collaborators and tokens

1. Invite a friend: **Settings → Collaborators → Add people** (they need write access).
2. Each person creates a fine-grained PAT at <https://github.com/settings/personal-access-tokens/new>:
   - Repository access: **Only select repositories** → this repository.
   - Repository permissions: **Contents: Read and write** and **Actions: Read and write**.
3. Open the Pages site, enter `owner/repo` and the token. The token is checked against `GET /user` and `GET /repos/{owner}/{repo}` (`permissions.push` must be true) and stored in `localStorage`. **Sign Out** removes it.

## 3a. Google sign-in gateway (no token for visitors)

Anyone with the link can open the page, but only `martin.davies@gmail.com` and `alistair.johnston@gmail.com` can sign in with Google. A Worker (`worker/`) does the Google sign-in, checks the email on **every** request, and holds the GitHub token as a secret. It forwards only a short allowlist of GitHub calls (`state.json`, `media/clip_N.gif`, `raw/clip_N.mp4` on the `data` branch, creating the `data` ref, listing runs, and dispatching `hunt`/`render`/`publish`). The browser only ever holds a signed 30-day session.

> The page itself is public static HTML, so a check done in the browser alone would not be a real lock. The email check and the token live in the Worker for that reason. Do not paste a GitHub token into `site/` or `config.json`.

One-time setup:

1. **Google OAuth client.** In the Google Cloud console create an OAuth consent screen (user type *External*, add both emails as test users) and an **OAuth client ID** of type *Web application*. Add the authorised redirect URI `https://<your-worker-url>/auth/callback`. Scopes used: `openid email profile`.
2. **GitHub token for the Worker.** Create a fine-grained PAT scoped to this repository only with **Contents: Read and write** and **Actions: Read and write**. It expires after at most a year; put a reminder in your calendar.
3. **Deploy the Worker** (needs Node 22.18+ and a Cloudflare account):
   ```bash
   cd worker
   npm install
   cf auth login
   cf deploy
   ```
4. **Set the Worker's settings as secrets** (`cf workers secrets --help` shows the exact command; it replaces `wrangler secret put`). Never put these in a file in the repo:
   | Name | Value |
   |---|---|
   | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | from step 1 |
   | `SESSION_SECRET` | random string, e.g. `node -e "console.log(require('crypto').randomBytes(32).toString('hex'))"` |
   | `GITHUB_TOKEN` | from step 2 |
   | `GITHUB_REPO` | `owner/repo` |
   | `SITE_URL` | your Pages URL, e.g. `https://<owner>.github.io/<repo>/` |
5. **Point the site at the Worker.** Edit `site/config.json`: set `"apiBase"` to the Worker URL (no trailing slash) and `"repo"` to `owner/repo`, then push to `main`. While `apiBase` is empty the page uses the personal-token sign-in from section 3 instead.

Changing who is allowed means editing `ALLOWED_EMAILS` in `worker/src/index.js` and running `cf deploy` again. Rotating `SESSION_SECRET` signs everyone out immediately. The Worker only answers browsers on the `SITE_URL` origin, so local previews on `localhost` need the token fallback.

Tests: `node --test worker/test/worker.test.mjs` (also run by `pytest`).

## 4. Public vs private repositories, and local uploads

- GitHub Pages on a **public** repository works on every plan. Pages for a **private** repository needs a paid GitHub plan; the site itself is then still public unless you use an Enterprise Cloud access-controlled site. Never put secrets in `site/`.
- Media is read through the authenticated GitHub API (not Pages), so it works for private repositories too.
- YouTube often blocks GitHub-hosted runner IPs ("Sign in to confirm you're not a bot"). Options: set `YOUTUBE_COOKIES_B64`, or use **Upload Local Video Clip (.mp4 / .webm)** in the Workbench (max 20 MB). Uploads go to `raw/clip_<id>.mp4` on `data` and skip `yt-dlp` entirely.

## 5. Local CLI development and testing

Requires Python 3.11+, `ffmpeg` and `ffprobe` on `PATH`.

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip
cp .env.example .env                     # then fill in keys
pytest -v

rrw --help
rrw status
rrw hunt --mode url --url "https://www.youtube.com/watch?v=VIDEO_ID" --show "The Really Wild Show" --default-tags "bbc, retro tv"
rrw hunt --mode show --show "ChuckleVision" --limit 3     # needs YOUTUBE_API_KEY
rrw hunt --mode custom --show "Custom" --query "Knightmare Treguard" --limit 2
rrw render --limit 1 [--retry-failed]
rrw rerender --clip-id 1 --start 0.5 --end 2.5 --caption "Oh dear"
rrw publish                              # dry run (default)
rrw publish --live --max-uploads 10      # real GIPHY uploads
rrw publish --export-tenor               # workspace/exports/tenor_upload_pack
rrw cleanup-raw
rrw merge-state --base base.json --ours ours.json --theirs theirs.json --out merged.json [--workspace DIR]
```

To preview the SPA locally: `python -m http.server -d site 8000`, open <http://localhost:8000>, and type `owner/repo` into the sign-in form. Settings come from `.env` (see `.env.example`).

## 6. Security

Anyone added as a collaborator has write access, and GitHub documents that any user with write access can read all repository secrets (a collaborator can edit a workflow to print them). Only add people you trust, and use API keys (Gemini, YouTube, GIPHY) that can be revoked and rotated, ideally with spending or quota limits.

Also: the Google session (or, in fallback mode, the PAT) sits in `localStorage`, so any script running on the same origin could read it. A stolen session works until it expires or `SESSION_SECRET` is rotated. The SPA builds its UI with `textContent` (no `innerHTML`) and loads no third-party scripts. `<owner>.github.io` is shared by all your project sites, so do not host untrusted pages under the same account.

## 7. Repository size

`rrw cleanup-raw` removes raw MP4s from the latest commit only. They remain in the `data` branch history, so the repository keeps growing. GitHub recommends repositories stay under about 1 GB and warns on files over 50 MiB (blocks over 100 MiB).

To recreate the orphan `data` branch from the current files when it gets large:

```bash
git clone --branch data --single-branch https://github.com/<owner>/<repo>.git data-work
cd data-work
git checkout --orphan data-new
git add -A
git commit -m "Recreate data branch from current files"
git push --force origin data-new:data      # destructive: rewrites history of `data` only
```

Run **Publish → cleanup_raw** first so raw MP4s are not carried over. Pause other workflows and tell collaborators to reload the page afterwards (open tabs hold the old `state.json` `sha`). GitHub may keep the old objects until it garbage-collects them.

## 8. Copyright

Clips of BBC, ITV and other broadcasters' programmes are copyrighted. Keep use private unless you accept the risk of takedowns when publishing publicly.

## 9. GIPHY limits

A GIPHY key created in the developer portal is rate-limited: 10 uploads per day and no channel `username`. `rrw publish --live` takes `--max-uploads` (default 10), stops cleanly after that many successful uploads or on HTTP 429, leaves remaining clips `approved` and prints how many remain. GIPHY recommends GIFs of 8 MB or less and 6 seconds or less. Uploaded GIFs are reachable by link, but appearing in GIPHY's public search is reported to need an approved Artist or Brand channel, so uploaded clips may not be searchable until the channel is approved.

The public Tenor API was shut down on 30 June 2026. Use **Download Tenor Pack (.zip)** (or `rrw publish --export-tenor`) and upload manually at tenor.com.
