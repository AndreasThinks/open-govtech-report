# Social bot (Mastodon and Bluesky)

Every Monday at 12:00 UTC, after the Sunday scrape, a GitHub Actions job posts what the
latest scrape added to the index. It compares the dataset after that scrape with the dataset
commit just before it, so it needs no state of its own.

Code: `src/govtech_scraper/social/`, runner `scripts/social_post.py`, workflow
`.github/workflows/social-post.yml` (scheduled and manual). It is deliberately separate from
`scrape-and-publish.yml`, which uses no paid services; this job may make one small LLM call.

## What it posts each week

At most about eight posts, in this order, each under 300 characters (Bluesky's limit):

1. **Digest.** New original repos this week, how many accounts and places, the three busiest
   places, the index total, and a link to `/week`.
2. **First code from a new place**, when a country or registry label appears for the first time.
3. **New government bodies.** The three largest new accounts (at least three original repos
   each) get a post of their own, linking to their Index page. Any others are rolled into one
   "Also new this week" post. On GitLab-style forges a body is the host and top-level group,
   so a new subgroup of a known body does not count.
4. **Novel new projects (spotlights), three by default.** Not the busiest repos: new ideas.
   Candidates are originals that first appeared this week, were created in the last 60 days,
   have a real description and content, and do not have a boilerplate name (`terraform`,
   `docs`, `demo`, `website`...) or a name three or more accounts already use. They are ranked
   by how unusual their description is against the whole index. If `OPENROUTER_API_KEY` is
   set, one LLM call (`anthropic/claude-haiku-5.5`, override with `SOCIAL_LLM_MODEL`; well
   under a cent) reads the top 30, picks up to three that look like genuinely new ideas for
   government, and writes a plain-English one-line summary (translating where needed).
   Without the key, or if the call fails, the top heuristic picks are posted with their own
   descriptions.

Safety: nothing is sent unless posting is switched on **and** credentials are set; if the diff
looks wrong (empty previous snapshot, or more than 25% of the index "new") or, on the
schedule, the latest scrape is more than four days old (so a failed scrape never repeats last
week's posts), it posts nothing;
one network failing does not stop the other; the step never fails the pipeline. Every run
writes the posts to `social-posts.json`, kept as a run artifact for 90 days. Mastodon posts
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
