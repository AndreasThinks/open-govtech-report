# Social bot (Mastodon and Bluesky)

A GitHub Actions job runs every day at 12:00 UTC. On Mondays, after the Sunday scrape, it
compares the dataset after that scrape with the dataset commit just before it, builds the week's
"Worth a look" picks, and posts the weekly news. From Tuesday to Sunday it posts the picks a
few at a time, so followers see one or two posts a day instead of a burst on Monday.
Scheduled runs use `--auto`: the first run that finds a new scrape without picks in the
ledger does the weekly part, so a missed or late Monday run catches up the next day; every
other run posts picks. Until the first weekly run, the site's picks are simply empty.

Code: `src/govtech_scraper/social/`, runner `scripts/social_post.py`, workflow
`.github/workflows/social-post.yml` (scheduled and manual). It is deliberately separate from
`scrape-and-publish.yml`, which uses no paid services; this job may make one small LLM call.

## What it posts each week

On Monday, in this order, each under 300 characters (Bluesky's limit):

1. **Digest.** New original repos this week, how many accounts and places, the three busiest
   places, the index total, and a link to `/week`.
2. **First code from a new place**, when a country or registry label appears for the first time.
3. **New government bodies.** The three largest new accounts (at least three original repos
   each) get a post of their own, linking to their Index page. Any others are rolled into one
   "Also new this week" post. On GitLab-style forges a body is the host and top-level group,
   so a new subgroup of a known body does not count.
Then, **Tuesday to Sunday, the Worth a look picks** (see below), each with its reason: what
is left of the week's picks, spread over the days to Sunday (usually one a day), alternating
kinds (a new idea, then something rising, then something reused, then an update). A second run
on the same day only retries a network that failed. New-body picks are not posted, because the
Monday posts already cover them. Manual runs can pick a mode: `weekly`, `drip`, or `weekly-all`
(the weekly news and every pick at once).

## Worth a look picks

Each week the job builds a short list of picks that the site shows on the homepage, at the top
of `/week` and on `/highlights` (with a feed at `/feeds/highlights.xml`), and the bot posts.
Code: `social/picks.py`. Four kinds, from different signals:

| Kind | Rule | At most |
| --- | --- | --- |
| New idea | First appeared this week, created in the last 60 days, real description and content, not a boilerplate or widely reused name, ranked by how unusual its description is | 3 |
| Rising | Original, not archived, created in the last 18 months, at least 5 stars gained since the scrape about four weeks earlier, ranked by gain against starting size (so +18 from 2 beats +100 from 5,000); lists of links are skipped | 2 |
| Reused | An original that a different government account forked this week (a subgroup forking its own group's code does not count) | 2 |
| New body | A new government account with at least three original repos | 1 |
| Update | A repo picked in the last 26 weeks that is now rising or reused, posted as a follow-up ("We featured it as a new project on 18 Oct; 2 → 20 stars since 8 Nov") with its earlier reason; at most one follow-up per repo in 26 weeks | 1 |

Rising and reused picks are not repeated within eight weeks. If `OPENROUTER_API_KEY` is set,
one LLM call (`anthropic/claude-haiku-5.5`, override with `SOCIAL_LLM_MODEL`; well under a cent)
reads the new, rising and reused candidates together, keeps only real public-sector work, and
writes a plain-English reason for each pick (translating where needed). Without the key, or if
the call fails, the top heuristic candidates are used with their own descriptions.

## The highlights ledger

Every run that passes the safety checks saves `highlights.json` to the repository's
`highlights` branch: each week's picks and every post sent, with its links. The site reads it
from `raw.githubusercontent.com` (set `GOVTECH_HIGHLIGHTS_URL` to read another copy) and caches
it for 15 minutes.

- **No reposts.** A week's picks are built once and reused by later runs (`--rebuild-picks` to
  redo them), and a post already sent to a network is never sent there again. A network that
  failed is retried on the next run.
- **Dry runs save picks too**, so a manual dry run before the scheduled one shows exactly what
  will be posted and puts the picks on the site.
- **Pulling a pick.** Edit `highlights.json` on the `highlights` branch and set
  `"hidden": true` on the pick. It disappears from the site within 15 minutes and is never
  posted. A rebuild keeps the flag.

Safety: nothing is sent unless posting is switched on **and** credentials are set; if the diff
looks wrong (empty previous snapshot, or more than 25% of the index "new") or, on the
schedule, the latest scrape is more than four days old (so a failed scrape never repeats last
week's posts), it posts nothing;
one network failing does not stop the other; the step never fails the pipeline. Every run
writes the posts to `social-posts.json`, kept as a run artifact for 90 days, and records them
in the highlights ledger. Mastodon posts
carry an idempotency key, so a retried run within the hour cannot double-post there.

## Setup

### 1. Mastodon

1. Create an account on an instance that allows bots, e.g. `mastodon.social`.
2. Edit profile: tick **"This is an automated account"** and say in the bio that it is a bot
   with a link to the Index.
3. Preferences > Development > **New application**. Name it "GovTech Index bot", untick all
   scopes except **`write:statuses`**, save, open it and copy **"Your access token"**.
4. The site footer links to the account with `rel="me"`, so putting
   `https://www.govtechindex.cloud` in a profile field shows it as verified (re-save the profile
   after a change to the site so the instance checks again).
5. In GitHub (Settings > Secrets and variables > Actions):
   - Variable `MASTODON_INSTANCE_URL` = `https://mastodon.social` (your instance)
   - Secret `MASTODON_ACCESS_TOKEN` = the token

### 2. Bluesky

1. Create an account at bsky.app. The handle is `govtechindex.cloud`: the site serves the
   account's DID at `/.well-known/atproto-did` (`BLUESKY_DID` in `api/pages.py`), so Bluesky
   verifies it over HTTPS with no DNS record. Use "I have my own domain" > "No DNS panel".
2. Settings > Privacy and security > **App passwords** > Add. Do not use the main password.
3. In GitHub:
   - Variable `BLUESKY_HANDLE` = `govtechindex.cloud` (no `@`)
   - Secret `BLUESKY_APP_PASSWORD` = the app password

### 3. Optional: LLM novelty judge

Secret `OPENROUTER_API_KEY` = an OpenRouter key (the worker's key on Railway works).

### 4. Try it, then switch it on

1. Actions > **Social posts** > Run workflow with *live* unticked. The log shows the
   posts for the latest week; nothing is sent.
2. Run it again with *live* ticked to send that week's posts for real.
3. Add the repository variable `SOCIAL_POSTING_ENABLED` = `true`. From then on it posts every
   Monday. Set it to anything else to pause.

## Running locally

```bash
uv run python scripts/social_post.py --previous-scrape --current-revision main
                                       # dry run: prints this week's posts
uv run python scripts/social_post.py ... --live   # posts, with credentials in the environment
```

## Adding X later

X charges per post (about $0.20 with a link in late 2026). Add an `XPoster` with a `post(text)`
method in `social/posters.py` and enable it from `posters_from_env`. X counts every link as
23 characters, so most posts fit its 280 limit, but the poster should check and shorten.
