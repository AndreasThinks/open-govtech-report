"""What changed between two published snapshots of the index.

Both snapshots are the ``government_repos_latest.parquet`` export. Comparing exports rather
than databases keeps this cheap (about 12 MB per side) and stateless: the previous side is
simply whatever the dataset held before this run, so a re-run after a successful post finds
nothing new and posts nothing.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DATASET = "AndreasThinks/government-github-repos"
PARQUET_PATH = "data/government_repos_latest.parquet"


@dataclass(frozen=True)
class Repo:
    html_url: str
    owner: str
    name: str
    country: str
    description: str = ""
    language: str | None = None
    stars: int = 0
    size_kb: int = 0
    topics: str = "[]"
    fork: bool = False
    archived: bool = False
    created_at: str = ""
    pushed_at: str = ""
    last_scraped: str = ""
    fork_source: str = ""

    @property
    def host(self) -> str:
        return urlsplit(self.html_url).netloc.lower()

    @property
    def account(self) -> str:
        """The government body behind a repo.

        GitHub owners are already accounts. On GitLab-style forges the owner is a nested group
        path (``gitlab.opencode.de/bmi/opendesk/component-code``); its first group is the body.
        """
        parts = self.owner.split("/")
        return self.owner if len(parts) == 1 else "/".join(parts[:2])

    @property
    def on_github(self) -> bool:
        return self.host in ("github.com", "www.github.com")


@dataclass
class NewAccount:
    account: str
    country: str
    repos: list[Repo]

    @property
    def originals(self) -> list[Repo]:
        return [r for r in self.repos if not r.fork]


@dataclass
class Changes:
    previous_total: int
    current: list[Repo]
    new_repos: list[Repo]
    new_accounts: list[NewAccount] = field(default_factory=list)
    new_countries: dict[str, list[NewAccount]] = field(default_factory=dict)

    @property
    def new_originals(self) -> list[Repo]:
        return [r for r in self.new_repos if not r.fork]

    @property
    def totals(self) -> dict[str, int]:
        return {
            "repos": len(self.current),
            "accounts": len({r.account for r in self.current}),
            "countries": len({r.country for r in self.current}),
        }

    @property
    def as_of(self) -> str:
        return max((r.last_scraped for r in self.current), default="")

    def busiest_countries(self, n: int = 3) -> list[tuple[str, int]]:
        return Counter(r.country for r in self.new_originals).most_common(n)

    @property
    def suspicious(self) -> str | None:
        """A reason not to trust this diff, e.g. the previous side was empty or re-keyed."""
        if not self.previous_total:
            return "previous snapshot is empty"
        if len(self.new_repos) > 0.25 * self.previous_total:
            return (
                f"{len(self.new_repos)} new repos against {self.previous_total} before; "
                "looks like a re-keyed or partial snapshot"
            )
        return None


def _skip_account(account: str) -> bool:
    # GitLab renames groups queued for deletion; they are not new bodies.
    return "deletion_scheduled" in account


def load_rows(path: str | Path, *, current_only: bool = True) -> list[Repo]:
    """Read a parquet export as Repo records.

    The previous side should keep every row (``current_only=False``): a repo flagged as gone
    last week that reappears is not new, and worker publications have flipped that flag.
    """
    import pyarrow.parquet as pq

    table = pq.read_table(str(path))
    columns = set(table.column_names)
    out: list[Repo] = []
    for row in table.to_pylist():
        if current_only and "current" in columns and row.get("current") not in (None, 1):
            continue
        out.append(
            Repo(
                html_url=row["html_url"],
                owner=row["owner"],
                name=row["name"],
                country=row.get("country") or "Unknown",
                description=(row.get("description") or "").strip(),
                language=row.get("language"),
                stars=row.get("stars") or 0,
                size_kb=row.get("size_kb") or 0,
                topics=row.get("topics") or "[]",
                fork=bool(row.get("fork")),
                archived=bool(row.get("archived")),
                created_at=row.get("created_at") or "",
                pushed_at=row.get("pushed_at") or "",
                last_scraped=row.get("last_scraped") or "",
                fork_source=row.get("fork_source") or "",
            )
        )
    return out


def download_parquet(revision: str, target_dir: str | Path, token: str | None = None) -> Path:
    """Fetch the parquet export at one dataset commit."""
    from huggingface_hub import hf_hub_download

    return Path(
        hf_hub_download(
            DATASET,
            PARQUET_PATH,
            repo_type="dataset",
            revision=revision,
            local_dir=str(Path(target_dir) / revision),
            token=token,
        )
    )


def compute_changes(previous: list[Repo], current: list[Repo]) -> Changes:
    seen_urls = {r.html_url for r in previous}
    seen_accounts = {r.account for r in previous}
    seen_countries = {r.country for r in previous}

    new_repos = [r for r in current if r.html_url not in seen_urls]

    by_account: dict[str, list[Repo]] = {}
    for repo in current:
        if repo.account not in seen_accounts and not _skip_account(repo.account):
            by_account.setdefault(repo.account, []).append(repo)
    new_accounts = [
        NewAccount(account=a, country=Counter(r.country for r in rs).most_common(1)[0][0], repos=rs)
        for a, rs in by_account.items()
    ]
    new_accounts.sort(key=lambda a: (-len(a.originals), a.account.lower()))

    new_countries: dict[str, list[NewAccount]] = {}
    for acc in new_accounts:
        if acc.country not in seen_countries:
            new_countries.setdefault(acc.country, []).append(acc)

    return Changes(
        previous_total=len(previous),
        current=current,
        new_repos=new_repos,
        new_accounts=new_accounts,
        new_countries=new_countries,
    )


def scrape_commits(token: str | None = None, max_commits: int = 150):
    """Yield ``(commit_id, scrape_timestamp)`` for the newest dataset commit of each scrape.

    Daily tagging commits keep the scrape timestamp of the scrape they build on, so the first
    commit seen with a new ``scrape_timestamp`` (walking back from the newest) is the latest
    published state of that scrape.
    """
    import json
    import urllib.request

    from huggingface_hub import HfApi

    seen: set[str] = set()
    commits = HfApi(token=token).list_repo_commits(DATASET, repo_type="dataset")
    for commit in commits[:max_commits]:
        url = f"https://huggingface.co/datasets/{DATASET}/resolve/{commit.commit_id}/data/manifest.json"
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=30) as response:
                stamp = json.load(response).get("scrape_timestamp")
        except Exception:  # noqa: BLE001 - commits without a manifest are skipped
            continue
        if stamp and stamp not in seen:
            seen.add(stamp)
            yield commit.commit_id, stamp


def previous_scrape_revision(token: str | None = None, max_commits: int = 60) -> str | None:
    """The newest dataset commit published before the latest weekly scrape."""
    for i, (commit_id, _) in enumerate(scrape_commits(token, max_commits)):
        if i == 1:
            return commit_id
    return None


def earlier_scrape_revision(token: str | None = None, *, min_days: float = 26,
                            max_commits: int = 150) -> tuple[str, str] | None:
    """The newest scrape at least ``min_days`` older than the latest one: the baseline for
    "rising" (stars gained over about four weeks). Returns ``(commit_id, scrape_timestamp)``."""
    from datetime import datetime, timedelta

    latest = None
    for commit_id, stamp in scrape_commits(token, max_commits):
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if latest is None:
            latest = when
        elif latest - when >= timedelta(days=min_days):
            return commit_id, stamp
    return None
