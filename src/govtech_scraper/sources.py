"""Where accounts come from: sources.yaml and the account-to-source index.

sources.yaml describes each upstream source and why it is trusted. Each submission file
names its `source:`. The API runs without the submissions folder (it ships as a package),
so `source_accounts.json` records which source each submitted account came from. It is
generated from submissions/pending/ by `govtech-scraper sources --write`, and a test keeps
it in step.
"""

import json
from functools import cache
from pathlib import Path

import yaml

SOURCES_PATH = Path(__file__).parent / "sources.yaml"
INDEX_PATH = Path(__file__).parent / "source_accounts.json"
REGISTRY = "government-github"
SERVERS = "government-servers"
COMMUNITY = "community"


@cache
def load_sources() -> tuple[dict, ...]:
    return tuple(yaml.safe_load(SOURCES_PATH.read_text())["sources"])


def submission_source_ids() -> set[str]:
    """Ids a submission file may name: registers and reviews, not the registry or servers."""
    return {s["id"] for s in load_sources() if s["kind"] in ("register", "review")}


def build_index(submissions) -> dict[str, dict[str, str]]:
    """{host: {owner (lower case): source id}} for every submission."""
    index: dict[str, dict[str, str]] = {}
    for sub in submissions:
        index.setdefault(sub.host.lower(), {})[sub.owner.lower()] = sub.source
    return {h: dict(sorted(o.items())) for h, o in sorted(index.items())}


def render_index(index: dict) -> str:
    return json.dumps(index, indent=1, sort_keys=True) + "\n"


@cache
def load_index() -> dict[str, dict[str, str]]:
    return json.loads(INDEX_PATH.read_text()) if INDEX_PATH.exists() else {}


def source_of(host: str, owner: str, servers: set[str]) -> str:
    """The source id for a repository owner as stored in the database.

    GitHub owners are logins; other owners are host-qualified paths such as
    gitlab.com/logius/nldoc, matched against submitted groups by their top levels.
    """
    host = host.lower()
    if host in servers:
        return SERVERS
    submitted = load_index().get(host, {})
    path = owner.lower()
    if host != "github.com" and path.startswith(host + "/"):
        path = path[len(host) + 1:]
    parts = path.split("/")
    for n in range(len(parts), 0, -1):
        hit = submitted.get("/".join(parts[:n]))
        if hit:
            return hit
    return REGISTRY if host == "github.com" else COMMUNITY
