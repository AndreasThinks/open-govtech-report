"""Post what the latest scrape found to Mastodon and Bluesky.

Compares the dataset after the latest weekly scrape with the dataset before it, builds the
week's "Worth a look" picks (new ideas, rising, reused, new bodies) into the highlights ledger,
then posts a weekly digest, alerts for new places and government bodies, and the picks.

The ledger (``--ledger``) records each week's picks and every post sent. A week's picks are
built once and reused by later runs, and a post already sent is never sent again.

Two modes, run once a day by the workflow:

- weekly (Mondays): diff the scrape, build the picks, post the digest and new places and
  bodies. With ``--picks-later`` the picks are left for the daily posts.
- ``--drip`` (Tuesday to Sunday): post the next picks from the ledger's latest week, spread so
  the week's picks are all out by Sunday. Needs only the ledger, no dataset download.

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
import math
import urllib.request
import os
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from govtech_scraper.social.changes import (
    DATASET,
    compute_changes,
    download_parquet,
    earlier_scrape_revision,
    load_rows,
    previous_scrape_revision,
)
from govtech_scraper.social.compose import compose_posts, drip_order, pick_post
from govtech_scraper.social.ledger import Ledger
from govtech_scraper.social.picks import QUOTA, build_picks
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
    parser.add_argument("--earlier", help="Parquet export about four weeks back (for rising)")
    parser.add_argument("--earlier-revision",
                        help="Dataset commit about four weeks back (default: found automatically "
                             "when a current revision is given)")
    parser.add_argument("--spotlights", type=int, default=QUOTA["new"],
                        help="Novel new projects to pick")
    parser.add_argument("--ledger", default="highlights.json",
                        help="Highlights ledger to read and update (picks and sent posts)")
    parser.add_argument("--rebuild-picks", action="store_true",
                        help="Rebuild this week's picks even if the ledger already has them")
    parser.add_argument("--max-accounts", type=int, default=3,
                        help="New government bodies posted one by one; the rest are rolled up")
    parser.add_argument("--no-llm", action="store_true", help="Skip the LLM novelty judge")
    parser.add_argument("--live", action="store_true", help="Actually post")
    parser.add_argument("--force", action="store_true", help="Post even if the diff looks wrong")
    parser.add_argument("--max-age-days", type=float, default=None,
                        help="Post nothing if the current scrape is older than this (so a "
                             "week with a failed scrape does not repeat last week's posts)")
    parser.add_argument("--picks-later", action="store_true",
                        help="Weekly run: post only the weekly news; --drip posts the picks")
    parser.add_argument("--drip", action="store_true",
                        help="Post the next picks from the ledger's latest week (daily run)")
    parser.add_argument("--auto", action="store_true",
                        help="Scheduled runs: weekly posts if the latest scrape has no picks in "
                             "the ledger yet (even if Monday's run was missed), otherwise --drip")
    parser.add_argument("--now", help="Pretend it is this ISO time (for --drip; testing)")
    parser.add_argument("--pause", type=float, default=20.0, help="Seconds between posts")
    parser.add_argument("--out", default="social-posts.json", help="Where to record the posts")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.auto:
        stamp = latest_scrape_timestamp()
        ledger = Ledger.load(args.ledger)
        if stamp and not has_week(ledger, stamp):
            print(f"Auto: no picks yet for the scrape of {stamp[:10]}; running the weekly posts.")
            args.picks_later = True
            if not (args.previous or args.previous_revision):
                args.previous_scrape = True
            if not args.current:
                args.current_revision = args.current_revision or "main"
            args.max_age_days = 4 if args.max_age_days is None else args.max_age_days
        else:
            print("Auto: this scrape already has picks; posting the next ones.")
            args.drip = True
    if args.drip:
        return drip(args)

    token = os.getenv("HF_TOKEN") or None
    if args.previous_scrape and not args.previous_revision:
        args.previous_revision = previous_scrape_revision(token)
        if not args.previous_revision:
            raise SystemExit("Could not find the dataset commit before the latest scrape")
        print(f"Previous scrape state: {args.previous_revision}")
    earlier_as_of = ""
    if args.current_revision and not (args.earlier or args.earlier_revision):
        found = earlier_scrape_revision(token)
        if found:
            args.earlier_revision, earlier_as_of = found
            print(f"Rising baseline: {args.earlier_revision} (scrape {earlier_as_of[:10]})")
    with tempfile.TemporaryDirectory() as workdir:
        previous = _load(args.previous, args.previous_revision, workdir, token,
                         current_only=False)
        current = _load(args.current, args.current_revision, workdir, token,
                        current_only=True)
        earlier = None
        if args.earlier or args.earlier_revision:
            earlier = _load(args.earlier, args.earlier_revision, workdir, token,
                            current_only=False)
            earlier_as_of = earlier_as_of or max((r.last_scraped for r in earlier), default="")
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

    ledger = Ledger.load(args.ledger)
    week = ledger.week(changes.as_of)
    if week is None or args.rebuild_picks:
        exclude, featured = set(), {}
        if changes.as_of:
            exclude = (ledger.recently_featured(changes.as_of)
                       | ledger.recently_featured(changes.as_of, 26, ("followup",)))
            featured = ledger.featured(changes.as_of)
        picks, method = build_picks(
            changes, earlier, earlier_as_of=earlier_as_of,
            quota={"new": args.spotlights},
            exclude=exclude, featured=featured,
            use_llm=not args.no_llm,
        )
        week = ledger.add_week(changes.as_of, picks, method)
        print(f"Built {len(picks)} picks ({method}) for the week of {week['week_of']}.")
    else:
        print(f"Using the {len(week['picks'])} picks already in the ledger for {week['week_of']}.")
    ledger.save(args.ledger)
    picks = Ledger.picks(week)
    for pick in picks:
        print(f"  [{pick.kind}] {pick.title}: {pick.summary}")

    posts = compose_posts(changes, [] if args.picks_later else picks,
                          max_accounts=args.max_accounts)
    print(f"\n{len(changes.new_originals)} new original repos, {len(changes.new_accounts)} new "
          f"accounts, {len(changes.new_countries)} new places; {len(posts)} posts.\n")

    return send(posts, week, ledger, args)


def _posters(args):
    live = args.live or os.getenv("SOCIAL_POSTING_ENABLED", "").lower() in ("1", "true", "yes")
    posters = posters_from_env(dict(os.environ)) if live else []
    if live and not posters:
        print("Live posting asked for, but no network credentials are set; dry run instead.")
    return posters or [DryRunPoster()]


def send(posts, week, ledger, args) -> int:
    """Post each one to every network it has not gone out on yet, recording as it goes."""
    posters = _posters(args)
    dry_run = isinstance(posters[0], DryRunPoster)
    record = {"dry_run": dry_run, "posts": []}
    failures = sent_any = 0
    for post in posts:
        targets = [p for p in posters if dry_run or p.name not in Ledger.sent_to(week, post.key)]
        if not targets:
            print(f"--- {post.kind}: already posted, skipping\n")
            continue
        if sent_any and not dry_run:
            time.sleep(args.pause)
        print(f"--- {post.kind} ({len(post.text)} chars)\n{post.text}\n")
        sent = {}
        for poster in targets:
            try:
                sent[poster.name] = poster.post(post.text)
            except Exception as exc:  # noqa: BLE001 - one network failing must not stop the other
                failures += 1
                sent[poster.name] = f"FAILED: {type(exc).__name__}: {exc}"
                print(f"    {poster.name} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sent_any += 1
        record["posts"].append({"kind": post.kind, "key": post.key, "text": post.text, "sent": sent})
        if not dry_run:
            Ledger.record(week, post.key, post.kind, post.text, sent,
                          at=args.now or datetime.now(UTC).isoformat(timespec="seconds"))
            ledger.save(args.ledger)  # after every post, so a crash cannot cause a repost

    Path(args.out).write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    return 1 if failures else 0


def latest_scrape_timestamp() -> str | None:
    url = (f"https://huggingface.co/datasets/{DATASET}/resolve/main/data/manifest.json")
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return json.load(response).get("scrape_timestamp")
    except Exception as exc:  # noqa: BLE001 - fall back to the daily posts
        print(f"Could not read the dataset manifest ({type(exc).__name__}); posting picks only.")
        return None


def has_week(ledger: Ledger, stamp: str) -> bool:
    """Whether the ledger already holds picks for this scrape. The ledger keys weeks by the
    newest ``last_scraped`` in the export, a little after the manifest's start time."""
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    for week in ledger.weeks:
        other = datetime.fromisoformat(week["scrape_timestamp"].replace("Z", "+00:00"))
        if abs(other - when) < timedelta(days=2):
            return True
    return False


def drip(args) -> int:
    """Today's share of the latest week's picks: what is left, spread over the days to Sunday.

    A pick that went out on one network but failed on another is retried first.
    """
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
    ledger = Ledger.load(args.ledger)
    week = ledger.weeks[0] if ledger.weeks else None
    scraped = datetime.fromisoformat(week["scrape_timestamp"]) if week else None
    if week is None or now - scraped > timedelta(days=8):
        reason = "no picks from the last eight days in the ledger"
        print(f"Not posting: {reason}.")
        Path(args.out).write_text(json.dumps({"skipped": reason}, indent=2) + "\n")
        return 0
    order = [pick_post(p) for p in drip_order(Ledger.picks(week))]
    partly = [p for p in order if Ledger.sent_to(week, p.key)]
    waiting = [p for p in order if not Ledger.sent_to(week, p.key)]
    days_left = 7 - now.weekday() if now.weekday() else 7  # today through Sunday
    today = waiting[: math.ceil(len(waiting) / days_left)]
    # A second run on the same day only retries failures; it does not take tomorrow's share.
    if any(k.startswith("pick:") and (v.get("posted_at") or "")[:10] == now.date().isoformat()
           for k, v in week.get("posts", {}).items()):
        today = []
    print(f"Week of {week['week_of']}: {len(waiting)} picks waiting, {days_left} days left; "
          f"posting {len(today)} today.\n")
    return send(partly + today, week, ledger, args)


if __name__ == "__main__":
    raise SystemExit(main())
