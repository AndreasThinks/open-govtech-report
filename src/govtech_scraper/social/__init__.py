"""Automatic social posts about what each weekly scrape found.

The pipeline is: compare two published parquet snapshots (``changes``), pick genuinely new
projects (``novelty``), build the week's "Worth a look" picks (``picks``, kept in the
``ledger`` the site also reads), write short posts (``compose``) and send them to every configured
network (``posters``). Nothing is sent unless credentials are set and dry run is off.
"""

from .changes import Changes, compute_changes, load_rows
from .compose import Post, compose_posts
from .posters import BlueskyPoster, DryRunPoster, MastodonPoster, Poster, posters_from_env

__all__ = [
    "BlueskyPoster",
    "Changes",
    "DryRunPoster",
    "MastodonPoster",
    "Post",
    "Poster",
    "compose_posts",
    "compute_changes",
    "load_rows",
    "posters_from_env",
]
