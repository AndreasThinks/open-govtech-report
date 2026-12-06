"""Post what the latest scrape found to Mastodon and Bluesky.

Compares the dataset after the latest weekly scrape with the dataset before it, then posts a
weekly digest, alerts for new places and government bodies, and a few novel new projects.

Dry run is the default. It posts only with ``--live`` (or ``SOCIAL_POSTING_ENABLED=true``)
and at least one network's credentials set; see docs/social-bot.md.

Examples:
    # The weekly workflow: latest scrape against the state it started from
    python scripts/social_post.py --previous-scrape --current-revision main --max-age-days 4

    # By hand: any two dataset commits
    python scripts/social_post.py --previous-revision 7b9ba3e --current-revision 7b8ac5a
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from govtech_scraper.social.changes import (
    compute_changes,
    download_parquet,
    load_rows,
    previous_scrape_revision,
)
from govtech_scraper.social.compose import compose_posts
from govtech_scraper.social.novelty import pick_spotlights
from govtech_scraper.social.posters import DryRunPoster, posters_from_env


def _load(path, revision, workdir, token, *, current_only):
    if revision and not path:
        path = download_parquet(revision, workdir, token)
    if path:
        return load_rows(path, current_only=current_only)
    raise SystemExit("Give a parquet path or a dataset revision for each side")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--previous", help="Parquet export before this run")
    parser.add_argument("--previous-revision", help="Dataset commit before this run")
    parser.add_argument("--previous-scrape", action="store_true",
                        help="Use the dataset commit from before the latest weekly scrape")
    parser.add_argument("--current", help="Parquet export of this run")
    parser.add_argument("--current-revision", help="Dataset commit of this run")
    parser.add_argument("--spotlights", type=int, default=3, help="Novel projects to post")
    parser.add_argument("--max-accounts", type=int, default=3,
                        help="New government bodies posted one by one; the rest are rolled up")
    parser.add_argument("--no-llm", action="store_true", help="Skip the LLM novelty judge")
    parser.add_argument("--live", action="store_true", help="Actually post")
    parser.add_argument("--force", action="store_true", help="Post even if the diff looks wrong")
    parser.add_argument("--max-age-days", type=float, default=None,
                        help="Post nothing if the current scrape is older than this (so a "
                             "week with a failed scrape does not repeat last week's posts)")
    parser.add_argument("--pause", type=float, default=20.0, help="Seconds between posts")
    parser.add_argument("--out", default="social-posts.json", help="Where to record the posts")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    token = os.getenv("HF_TOKEN") or None
    if args.previous_scrape and not args.previous_revision:
        args.previous_revision = previous_scrape_revision(token)
        if not args.previous_revision:
            raise SystemExit("Could not find the dataset commit before the latest scrape")
        print(f"Previous scrape state: {args.previous_revision}")
    with tempfile.TemporaryDirectory() as workdir:
        previous = _load(args.previous, args.previous_revision, workdir, token,
                         current_only=False)
        current = _load(args.current, args.current_revision, workdir, token,
                        current_only=True)
    changes = compute_changes(previous, current)

    reason = changes.suspicious
    if args.max_age_days is not None and not reason:
        scraped = datetime.fromisoformat(changes.as_of) if changes.as_of else None
        if scraped is None or datetime.now(UTC) - scraped > timedelta(days=args.max_age_days):
            reason = f"latest scrape ({changes.as_of or 'unknown'}) is older than " \
                     f"{args.max_age_days:g} days"
    if reason and not args.force:
        print(f"Not posting: {reason}. Re-run with --force if this is real.")
        Path(args.out).write_text(json.dumps({"skipped": reason}, indent=2) + "\n")
        return 0

    spotlights = pick_spotlights(changes, args.spotlights, use_llm=not args.no_llm)
    posts = compose_posts(changes, spotlights, max_accounts=args.max_accounts)
    print(f"{len(changes.new_originals)} new original repos, {len(changes.new_accounts)} new "
          f"accounts, {len(changes.new_countries)} new places; {len(posts)} posts.\n")

    live = args.live or os.getenv("SOCIAL_POSTING_ENABLED", "").lower() in ("1", "true", "yes")
    posters = posters_from_env(dict(os.environ)) if live else []
    if live and not posters:
        print("Live posting asked for, but no network credentials are set; dry run instead.")
    if not posters:
        posters = [DryRunPoster()]

    record = {"dry_run": isinstance(posters[0], DryRunPoster), "posts": []}
    failures = 0
    for i, post in enumerate(posts):
        print(f"--- {post.kind} ({len(post.text)} chars)\n{post.text}\n")
        sent = {}
        for poster in posters:
            try:
                sent[poster.name] = poster.post(post.text)
            except Exception as exc:  # noqa: BLE001 - one network failing must not stop the other
                failures += 1
                sent[poster.name] = f"FAILED: {type(exc).__name__}: {exc}"
                print(f"    {poster.name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        record["posts"].append({"kind": post.kind, "text": post.text, "sent": sent})
        if not record["dry_run"] and i + 1 < len(posts):
            time.sleep(args.pause)

    Path(args.out).write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
