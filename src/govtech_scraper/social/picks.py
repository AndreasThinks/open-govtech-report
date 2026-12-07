"""This week's "Worth a look" picks: the short list the site and the social bot share.

Four kinds of pick, each from a different signal in the weekly snapshots:

- ``new``: a project that first appeared this week and looks like a genuinely new idea
  (the novelty shortlist in ``novelty.py``).
- ``rising``: a young repo gaining stars fast for its size over about four weeks. Raw star
  gains reward famous old projects, so the score is the gain relative to where it started.
- ``reused``: an original that another government account forked this week.
- ``new_body``: a government account seen for the first time, with a few original repos.
- ``followup``: a repo featured in an earlier week that is now rising or being reused. These
  were vetted when first featured, so they skip the judge and keep their earlier summary.

One optional LLM call (the same OpenRouter judge as the spotlights) vets the new, rising and
reused candidates together and writes a one-line plain-English reason for each pick. Without a
key, or if the call fails, the top heuristic candidates are used with their own descriptions.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote

from .changes import Changes, Repo
from .novelty import DEFAULT_MODEL, OPENROUTER_URL, _parse_picks, shortlist

logger = logging.getLogger(__name__)

# How many of each kind make the week's list (5 to 8 picks in all).
QUOTA = {"new": 3, "rising": 2, "reused": 2, "new_body": 1, "followup": 1}
# Collections of links and personal setups can rise fast but are not government work to promote.
NOT_WORK = re.compile(r"(^|[-_ ])(awesome|dotfiles|cheatsheet|list-of|links)([-_ ]|$)|\bcurated list\b|"
                      r"\blist of\b", re.IGNORECASE)


def site_url() -> str:
    return os.getenv("GOVTECH_SITE_URL", "https://www.govtechindex.cloud").rstrip("/")


def _parse(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def repo_page(repo: Repo) -> str:
    return f"{site_url()}/repo/{quote(repo.owner, safe='/')}/{quote(repo.name)}"


def account_page(account: str, sample: Repo) -> str:
    if sample.on_github:
        return f"{site_url()}/account/{quote(account)}"
    return f"https://{account}"


@dataclass
class Pick:
    kind: str  # new | rising | reused | new_body | followup
    key: str  # the repo's html_url, or the account for new_body
    title: str
    country: str
    description: str
    url: str  # page on the Index
    source_url: str  # the repo or account itself
    stars: int = 0
    language: str | None = None
    created_at: str = ""
    evidence: dict = field(default_factory=dict)
    score: float = 0.0
    summary: str = ""  # one-line reason; the description when no LLM wrote one
    hidden: bool = False

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.key}"

    def to_dict(self) -> dict:
        return {"id": self.id, **asdict(self)}

    @classmethod
    def from_dict(cls, data: dict) -> Pick:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


def _from_repo(kind: str, repo: Repo, score: float, evidence: dict | None = None) -> Pick:
    return Pick(
        kind=kind,
        key=repo.html_url,
        title=f"{repo.owner}/{repo.name}",
        country=repo.country,
        description=repo.description,
        url=repo_page(repo),
        source_url=repo.html_url,
        stars=repo.stars,
        language=repo.language,
        created_at=repo.created_at,
        evidence=evidence or {},
        score=round(score, 3),
        summary=repo.description,
    )


# ---------------------------------------------------------------------------- candidates


def new_candidates(changes: Changes, limit: int = 30) -> list[Pick]:
    return [_from_repo("new", s.repo, s.score) for s in shortlist(changes, limit=limit)]


def rising_candidates(changes: Changes, earlier: list[Repo], *, since: str = "",
                      max_age_days: int = 548, min_gain: int = 5, limit: int = 15,
                      exclude: set[str] = frozenset()) -> list[Pick]:
    """Young originals that gained stars fast for their size since an earlier snapshot."""
    before = {r.html_url: r.stars for r in earlier}
    ref = _parse(changes.as_of)
    cutoff = ref - timedelta(days=max_age_days) if ref else None
    scored: list[tuple[float, Repo, int]] = []
    for repo in changes.current:
        if repo.fork or repo.archived or repo.html_url in exclude or repo.html_url not in before:
            continue
        created = _parse(repo.created_at)
        if cutoff and (created is None or created < cutoff):
            continue
        if not repo.description or NOT_WORK.search(f"{repo.name} {repo.description}"):
            continue
        start = before[repo.html_url]
        gain = repo.stars - start
        if gain < min_gain:
            continue
        scored.append((gain / (start + 10), repo, start))
    scored.sort(key=lambda t: -t[0])
    out, owners = [], set()
    for score, repo, start in scored:
        if repo.account in owners:
            continue
        owners.add(repo.account)
        out.append(_from_repo("rising", repo, score, {
            "stars_before": start, "stars_now": repo.stars, "since": since[:10]}))
        if len(out) >= limit:
            break
    return out


def reused_candidates(changes: Changes, *, limit: int = 15,
                      exclude: set[str] = frozenset()) -> list[Pick]:
    """Originals that a different government account forked for the first time this week."""
    parents: dict[str, Repo] = {}
    for repo in changes.current:
        if not repo.fork:
            parents[f"{repo.owner}/{repo.name}".lower()] = repo
            parents[repo.html_url.lower()] = repo
    forks_by_parent: dict[str, list[Repo]] = defaultdict(list)
    for fork in changes.new_repos:
        if not fork.fork or not fork.fork_source:
            continue
        parent = parents.get(fork.fork_source.lower())
        # A subgroup forking its own group's code is housekeeping, not reuse.
        if parent is None or parent.account.lower() == fork.account.lower():
            continue
        if parent.html_url in exclude or parent.archived:
            continue
        forks_by_parent[parent.html_url].append(fork)
    scored = []
    for url, forks in forks_by_parent.items():
        parent = parents[url.lower()]
        accounts = sorted({f.account for f in forks})
        abroad = {f.country for f in forks} - {parent.country}
        score = len(accounts) + 2 * len(abroad) + 0.1 * math.log1p(parent.stars)
        evidence = {"reused_by": [{"account": a, "country": next(f.country for f in forks if f.account == a)}
                                  for a in accounts]}
        scored.append(_from_repo("reused", parent, score, evidence))
    scored.sort(key=lambda p: -p.score)
    return scored[:limit]


def new_body_candidates(changes: Changes, *, min_repos: int = 3, limit: int = 3) -> list[Pick]:
    out = []
    for account in changes.new_accounts:
        originals = account.originals
        if len(originals) < min_repos:
            continue
        described = [r for r in originals if r.description]
        newest = max(described or originals, key=lambda r: r.pushed_at or "")
        summary = f"{len(originals)} public repos, including {newest.name}"
        if newest.description:
            summary += f": {newest.description}"
        out.append(Pick(
            kind="new_body",
            key=account.account,
            title=account.account,
            country=account.country,
            description=newest.description,
            url=account_page(account.account, account.repos[0]),
            source_url=(f"https://github.com/{account.account}" if account.repos[0].on_github
                        else f"https://{account.account}"),
            stars=sum(r.stars for r in originals),
            evidence={"repos": len(originals)},
            score=float(len(originals)),
            summary=summary[:200],
        ))
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------- judge

JUDGE_PROMPT = """You help run the Open GovTech Index, which tracks public code from government \
bodies worldwide. Each week it features a few repositories under "Worth a look". Below are \
candidates of three kinds:

- "new": published for the first time this week. Pick up to {new} that look genuinely NOVEL: \
a new idea, a new approach, or a new kind of public service tool other governments would find \
interesting.
- "rising": a young repository gaining stars quickly. Pick up to {rising}.
- "reused": another government body has just forked it. Pick up to {reused}.

For every kind, skip routine or unsuitable work: configuration, infrastructure, internal admin \
tools, course or training material, documentation sites, small plugins, data dumps, lists of \
links, personal projects, or anything you cannot understand from the description. Popularity \
alone does not qualify. Pick fewer, or none, if nothing qualifies.

For each pick write a plain-English sentence on what it does and why it is interesting, at most \
120 characters, no hashtags, no hype words, no emoji. Translate if the description is not in \
English.

Reply with JSON only: {{"picks": [{{"id": <id>, "summary": "<summary>"}}]}}

Candidates:
{items}"""


def judge(candidates: list[Pick], quota: dict[str, int], *, api_key: str,
          model: str = DEFAULT_MODEL, timeout: int = 60) -> list[Pick]:
    items = "\n".join(
        json.dumps({
            "id": i,
            "kind": c.kind,
            "repo": c.title,
            "country": c.country,
            "language": c.language,
            "created": c.created_at[:10],
            "stars": c.stars,
            **({"evidence": c.evidence} if c.evidence else {}),
            "description": c.description[:300],
        }, ensure_ascii=False)
        for i, c in enumerate(candidates)
    )
    prompt = JUDGE_PROMPT.format(new=quota.get("new", 0), rising=quota.get("rising", 0),
                                 reused=quota.get("reused", 0), items=items)
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": 4000,
    }).encode()
    request = urllib.request.Request(
        OPENROUTER_URL, data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                 "X-Title": "Open GovTech Index highlights"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read())
    out: list[Pick] = []
    taken: dict[str, int] = defaultdict(int)
    for pick in _parse_picks(payload):
        if not isinstance(pick, dict):
            continue
        idx = pick.get("id")
        summary = " ".join(str(pick.get("summary", "")).split())[:140]
        if not (isinstance(idx, int) and 0 <= idx < len(candidates) and summary):
            continue
        chosen = candidates[idx]
        if taken[chosen.kind] >= quota.get(chosen.kind, 0) or any(o.key == chosen.key for o in out):
            continue
        taken[chosen.kind] += 1
        chosen.summary = summary
        out.append(chosen)
    return out


def _heuristic(candidates: list[Pick], quota: dict[str, int]) -> list[Pick]:
    out, taken, keys = [], defaultdict(int), set()
    for c in candidates:  # candidates arrive best first within each kind
        if taken[c.kind] < quota.get(c.kind, 0) and c.key not in keys:
            taken[c.kind] += 1
            keys.add(c.key)
            out.append(c)
    return out


def followup_from(candidate: Pick, earlier: dict) -> Pick:
    """A repo featured before that is now rising or reused: an update on an earlier pick."""
    return Pick(
        kind="followup",
        key=candidate.key,
        title=candidate.title,
        country=candidate.country,
        description=candidate.description,
        url=candidate.url,
        source_url=candidate.source_url,
        stars=candidate.stars,
        language=candidate.language,
        created_at=candidate.created_at,
        evidence={**candidate.evidence, "now": candidate.kind,
                  "featured_on": earlier.get("week_of", ""), "featured_as": earlier.get("kind", "")},
        score=candidate.score,
        summary=earlier.get("summary") or candidate.summary,
    )


def build_picks(changes: Changes, earlier: list[Repo] | None = None, *, earlier_as_of: str = "",
                quota: dict[str, int] | None = None, exclude: set[str] = frozenset(),
                featured: dict[str, dict] | None = None,
                use_llm: bool = True) -> tuple[list[Pick], str]:
    """The week's picks, in display order, and how they were chosen ("llm" or "heuristic").

    ``exclude`` holds repo URLs that should not be picked as rising or reused this week
    (featured that way recently, or already followed up). ``featured`` maps repo URLs picked
    in earlier weeks to that pick (``week_of``, ``kind``, ``summary``): if one of them is now
    rising or reused, it becomes a follow-up instead of a fresh pick.
    """
    quota = {**QUOTA, **(quota or {})}
    featured = featured or {}
    signals = [
        *(rising_candidates(changes, earlier, since=earlier_as_of, exclude=exclude)
          if earlier else []),
        *reused_candidates(changes, exclude=exclude),
    ]
    followups, seen = [], set()
    for c in sorted((c for c in signals if c.key in featured), key=lambda c: -c.score):
        if c.key not in seen:
            seen.add(c.key)
            followups.append(followup_from(c, featured[c.key]))
    judged = [*new_candidates(changes), *(c for c in signals if c.key not in featured)]
    bodies = new_body_candidates(changes)[: quota["new_body"]]
    method = "heuristic"
    picks: list[Pick] | None = None
    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if use_llm and api_key and judged:
        try:
            picks = judge(judged, quota, api_key=api_key,
                          model=os.getenv("SOCIAL_LLM_MODEL", DEFAULT_MODEL))
            method = "llm"
        except Exception as exc:  # noqa: BLE001 - the heuristic is a safe fallback
            logger.warning("Highlights judge failed (%s: %s); using heuristic picks",
                           type(exc).__name__, str(exc)[:200])
    if picks is None:
        picks = _heuristic(judged, quota)
    order = {"new": 0, "rising": 1, "reused": 2}
    picks.sort(key=lambda p: (order.get(p.kind, 9), -p.score))
    return picks + followups[: quota["followup"]] + bodies, method
