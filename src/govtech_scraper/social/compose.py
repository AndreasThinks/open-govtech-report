"""Turn a week's changes into short posts that fit every network.

Bluesky allows 300 characters and counts links in full, so every post is written to fit 300
characters as-is. Mastodon (500) and X (280 with links counted as 23) accept the same text.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import quote

from .changes import Changes, NewAccount
from .novelty import Spotlight

MAX_CHARS = 300
HASHTAGS = "#GovTech #OpenSource"


def site_url() -> str:
    return os.getenv("GOVTECH_SITE_URL", "https://www.govtechindex.cloud").rstrip("/")


@dataclass(frozen=True)
class Post:
    kind: str  # digest | new_country | new_account | new_accounts_rollup | spotlight
    text: str

    def __post_init__(self):
        if len(self.text) > MAX_CHARS:
            raise ValueError(f"{self.kind} post is {len(self.text)} chars (max {MAX_CHARS})")


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    return cut + "…"


def _fit(head: str, body: str, tail: str) -> str:
    """Join head, body and tail on separate lines, shortening only the body to fit."""
    room = MAX_CHARS - len(head) - len(tail) - 2
    parts = [head, _clip(body, room) if room > 10 else "", tail]
    return "\n".join(p for p in parts if p)


def _n(value: int) -> str:
    return f"{value:,}"


def _plural(n: int, word: str, plural: str | None = None) -> str:
    return f"{_n(n)} {word if n == 1 else (plural or word + 's')}"


def account_link(account: NewAccount) -> str:
    sample = account.repos[0]
    if sample.on_github:
        return f"{site_url()}/account/{quote(account.account)}"
    return f"https://{account.account}"  # forge group page; the index lists full group paths


def digest(changes: Changes) -> Post | None:
    new = changes.new_originals
    if not new:
        return None
    accounts = len({r.account for r in new})
    countries = len({r.country for r in new})
    totals = changes.totals
    busiest = ", ".join(f"{c} ({_n(n)})" for c, n in changes.busiest_countries(3))
    lines = [
        (f"📦 This week in the Open GovTech Index: {_plural(len(new), 'new public repo')} "
         f"from {_plural(accounts, 'government account')} in {_plural(countries, 'place')}."),
        f"Busiest: {busiest}." if busiest else "",
        f"Now tracking {_n(totals['repos'])} public repos across {_n(totals['countries'])} places.",
        f"{site_url()}/week",
        HASHTAGS,
    ]
    text = "\n".join(line for line in lines if line)
    if len(text) > MAX_CHARS:  # drop the busiest line before anything else
        text = "\n".join(line for line in lines if line and not line.startswith("Busiest"))
    return Post("digest", text)


def new_country(country: str, accounts: list[NewAccount]) -> Post:
    repos = sum(len(a.originals) for a in accounts)
    names = ", ".join(a.account for a in accounts[:3])
    head = f"🌍 First public code from {country} in the Open GovTech Index!"
    body = (f"{_plural(repos, 'repo')} from {_plural(len(accounts), 'account')}: {names}"
            + (f" and {len(accounts) - 3} more." if len(accounts) > 3 else "."))
    return Post("new_country", _fit(head, body, f"{account_link(accounts[0])}\n{HASHTAGS}"))


def new_account(account: NewAccount) -> Post:
    originals = account.originals
    head = f"🏛️ New in the Open GovTech Index: {account.account} ({account.country})"
    newest = max(originals, key=lambda r: r.pushed_at or "", default=None)
    body = f"{_plural(len(originals), 'public repo')}"
    if newest is not None:
        body += f", most recently active: {newest.name}"
        if newest.description:
            body += f" ({newest.description})"
    return Post("new_account", _fit(head, body + ".", account_link(account)))


def rollup(accounts: list[NewAccount]) -> Post:
    names = [f"{a.account} ({a.country})" for a in accounts]
    shown: list[str] = []
    tail = f"{site_url()}/countries"
    for name in names:
        rest = len(names) - len(shown) - 1
        trial = "Also new this week: " + ", ".join(shown + [name]) + (
            f" and {rest} more." if rest else ".")
        if len(trial) + len(tail) + 1 > MAX_CHARS:
            break
        shown.append(name)
    rest = len(names) - len(shown)
    body = "Also new this week: " + ", ".join(shown) + (f" and {rest} more." if rest else ".")
    return Post("new_accounts_rollup", body + "\n" + tail)


def spotlight(item: Spotlight) -> Post:
    repo = item.repo
    team = repo.owner.split("/")[-1]
    head = f"✨ New government project: {repo.name}, from {team} ({repo.country})"
    if len(head) > 140:
        head = f"✨ New government project from {repo.country}: {_clip(repo.name, 60)}"
    return Post("spotlight", _fit(head, item.summary, repo.html_url))


def compose_posts(changes: Changes, spotlights: list[Spotlight], *, max_accounts: int = 3,
                  min_account_repos: int = 3) -> list[Post]:
    """Digest first, then new places, new bodies (capped, rest rolled up), then spotlights."""
    posts: list[Post] = []
    if (d := digest(changes)) is not None:
        posts.append(d)

    in_new_country = set()
    for country, accounts in changes.new_countries.items():
        accounts = [a for a in accounts if a.originals]
        if accounts:
            posts.append(new_country(country, accounts))
            in_new_country.update(a.account for a in accounts)

    notable = [a for a in changes.new_accounts
               if a.account not in in_new_country and len(a.originals) >= min_account_repos]
    for account in notable[:max_accounts]:
        posts.append(new_account(account))
    if len(notable) > max_accounts:
        posts.append(rollup(notable[max_accounts:]))

    posts.extend(spotlight(s) for s in spotlights)
    return posts
