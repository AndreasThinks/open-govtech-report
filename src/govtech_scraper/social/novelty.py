"""Pick new government projects that are genuinely novel, not just busy.

Two stages:

1. A free heuristic shortlist. Candidates are repos that first appeared this week, were
   created recently, are originals (not forks), have a real description and some content, and
   do not have a boilerplate or widely reused name. They are ranked by how unusual their
   description is against the whole index (mean IDF of its rarest words), with a small boost
   for early signs of life.
2. An optional LLM judge (OpenRouter, one call, well under a cent) that reads the shortlist,
   picks the ones that look like new ideas or new approaches for government, and writes a
   one-line English summary. Without ``OPENROUTER_API_KEY``, or if the call fails, the
   heuristic's top picks are used with their own descriptions.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from .changes import Changes, Repo

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

BOILERPLATE = re.compile(
    r"(^|[-_.])(test|tests|testing|demo|example|examples|sample|template|sandbox|playground|"
    r"poc|hello|helloworld|workshop|tutorial|training|course|exercise|homework|dotfiles|"
    r"config|configs|terraform|infra|infrastructure|deploy|deployment|helm|charts|backup|"
    r"archive|old|legacy|docs|documentation|website|homepage|site|pages|blog|wiki)([-_.]|$)"
    r"|^\.github$|\.github\.io$",
    re.IGNORECASE,
)
WORD = re.compile(r"[a-zà-ÿ][a-zà-ÿ0-9\-]{2,}")


@dataclass
class Spotlight:
    repo: Repo
    summary: str
    score: float


def _words(text: str) -> set[str]:
    return set(WORD.findall(text.lower()))


def _parse(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def shortlist(changes: Changes, *, limit: int = 30, max_age_days: int = 60) -> list[Spotlight]:
    originals = [r for r in changes.current if not r.fork]
    if not originals:
        return []
    doc_freq: Counter[str] = Counter()
    for repo in originals:
        doc_freq.update(_words(repo.description))
    name_freq = Counter(r.name.lower() for r in originals)
    total = len(originals)

    ref = _parse(changes.as_of)
    cutoff = (ref - timedelta(days=max_age_days)) if ref else None

    scored: list[Spotlight] = []
    for repo in changes.new_originals:
        created = _parse(repo.created_at)
        if cutoff and (created is None or created < cutoff):
            continue  # an old repo that just entered the index is not a new project
        if repo.archived or repo.size_kb <= 0 or len(repo.description) < 25:
            continue
        if BOILERPLATE.search(repo.name) or name_freq[repo.name.lower()] >= 3:
            continue
        words = _words(repo.description)
        if len(words) < 3:
            continue
        idf = sorted((math.log(total / (1 + doc_freq[w])) for w in words), reverse=True)[:5]
        rarity = sum(idf) / len(idf)
        pushed = _parse(repo.pushed_at)
        alive = 0.5 if (created and pushed and pushed - created > timedelta(days=1)) else 0.0
        score = rarity * (1 + 0.15 * math.log1p(repo.stars)) + alive
        scored.append(Spotlight(repo=repo, summary=repo.description, score=round(score, 3)))

    scored.sort(key=lambda s: -s.score)
    picked, owners = [], set()
    for item in scored:  # at most one per account, so one busy team cannot fill the list
        if item.repo.account in owners:
            continue
        owners.add(item.repo.account)
        picked.append(item)
        if len(picked) >= limit:
            break
    return picked


JUDGE_PROMPT = """You help run a social account for the Open GovTech Index, which tracks public \
code from government bodies worldwide. Below are repositories that government accounts \
published for the first time this week.

Pick up to {k} that look genuinely NOVEL: a new idea, a new approach, or a new kind of public \
service tool that other governments would find interesting. Do NOT pick routine work: \
configuration, infrastructure, internal admin tools, course or training material, \
documentation sites, small plugins, data dumps, or anything you cannot understand from the \
description. Popularity does not matter. Pick fewer, or none, if nothing qualifies.

For each pick write a plain-English summary of what it does, at most 120 characters, no \
hashtags, no hype words, no emoji. Translate if the description is not in English.

Reply with JSON only: {{"picks": [{{"id": <id>, "summary": "<summary>"}}]}}

Repositories:
{items}"""


def judge(candidates: list[Spotlight], k: int, *, api_key: str, model: str = DEFAULT_MODEL,
          timeout: int = 60) -> list[Spotlight]:
    items = "\n".join(
        json.dumps({
            "id": i,
            "repo": f"{c.repo.owner}/{c.repo.name}",
            "country": c.repo.country,
            "language": c.repo.language,
            "created": c.repo.created_at[:10],
            "stars": c.repo.stars,
            "description": c.repo.description[:300],
        }, ensure_ascii=False)
        for i, c in enumerate(candidates)
    )
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": JUDGE_PROMPT.format(k=k, items=items)}],
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
        "max_tokens": 800,
    }).encode()
    request = urllib.request.Request(
        OPENROUTER_URL,
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                 "X-Title": "Open GovTech Index social bot"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read())
    text = payload["choices"][0]["message"]["content"]
    text = text[text.find("{"): text.rfind("}") + 1]
    picks = json.loads(text).get("picks", [])
    out: list[Spotlight] = []
    for pick in picks:
        idx = pick.get("id")
        summary = " ".join(str(pick.get("summary", "")).split())[:140]
        valid = isinstance(idx, int) and 0 <= idx < len(candidates) and summary
        if valid and all(o.repo is not candidates[idx].repo for o in out):
            out.append(Spotlight(candidates[idx].repo, summary, candidates[idx].score))
    return out[:k]


def pick_spotlights(changes: Changes, k: int = 3, *, use_llm: bool = True) -> list[Spotlight]:
    if k <= 0:
        return []
    candidates = shortlist(changes)
    if not candidates:
        return []
    api_key = os.getenv("OPENROUTER_API_KEY", "")
    if use_llm and api_key:
        try:
            return judge(candidates, k, api_key=api_key,
                         model=os.getenv("SOCIAL_LLM_MODEL", DEFAULT_MODEL))
        except Exception as exc:  # noqa: BLE001 - the heuristic is a safe fallback
            logger.warning("LLM judge failed (%s); using heuristic picks", type(exc).__name__)
    return candidates[:k]
