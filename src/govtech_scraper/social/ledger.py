"""The highlights ledger: every week's picks and what the bot has posted.

One small JSON file, kept on the repository's ``highlights`` branch (see
``.github/workflows/social-post.yml``). The site reads it for "Worth a look", and the bot reads
it so a re-run never reposts: a post whose key is already recorded as sent is skipped.

To pull a pick, set ``"hidden": true`` on it in ``highlights.json`` on that branch. Hidden picks
are neither shown on the site nor posted.

Shape::

    {"version": 1, "updated_at": "...",
     "weeks": [{"week_of": "2026-12-06", "scrape_timestamp": "...", "built_at": "...",
                "method": "llm", "picks": [{...Pick...}],
                "posts": {"<post key>": {"kind": "...", "text": "...", "sent": {...},
                                         "posted_at": "..."}}}]}

Weeks are newest first.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .picks import Pick

VERSION = 1
MAX_WEEKS = 104


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Ledger:
    def __init__(self, data: dict | None = None):
        data = data or {}
        self.data = {"version": VERSION, "updated_at": data.get("updated_at"),
                     "weeks": list(data.get("weeks") or [])}

    @classmethod
    def load(cls, path: str | Path) -> Ledger:
        path = Path(path)
        if not path.exists() or not path.read_text().strip():
            return cls()
        return cls(json.loads(path.read_text()))

    def save(self, path: str | Path) -> None:
        self.data["updated_at"] = _now()
        self.data["weeks"] = self.data["weeks"][:MAX_WEEKS]
        Path(path).write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n")

    @property
    def weeks(self) -> list[dict]:
        return self.data["weeks"]

    def week(self, scrape_timestamp: str) -> dict | None:
        return next((w for w in self.weeks if w.get("scrape_timestamp") == scrape_timestamp), None)

    def add_week(self, scrape_timestamp: str, picks: list[Pick], method: str) -> dict:
        entry = self.week(scrape_timestamp)
        posts = entry.get("posts", {}) if entry else {}
        hidden = {p["id"] for p in (entry or {}).get("picks", []) if p.get("hidden")}
        new = {
            "week_of": scrape_timestamp[:10],
            "scrape_timestamp": scrape_timestamp,
            "built_at": _now(),
            "method": method,
            "picks": [{**p.to_dict(), "hidden": p.hidden or p.id in hidden} for p in picks],
            "posts": posts,
        }
        self.data["weeks"] = [w for w in self.weeks if w.get("scrape_timestamp") != scrape_timestamp]
        self.data["weeks"].append(new)
        self.data["weeks"].sort(key=lambda w: w.get("scrape_timestamp") or "", reverse=True)
        return new

    @staticmethod
    def picks(entry: dict, *, include_hidden: bool = False) -> list[Pick]:
        return [Pick.from_dict(p) for p in entry.get("picks", [])
                if include_hidden or not p.get("hidden")]

    def recently_featured(self, before: str, weeks: int = 8,
                          kinds: tuple[str, ...] = ("rising", "reused")) -> set[str]:
        """Repo URLs featured as rising or reused in the ``weeks`` before ``before``."""
        when = datetime.fromisoformat(before.replace("Z", "+00:00"))
        floor = (when - timedelta(weeks=weeks)).isoformat()
        return {
            p["key"]
            for w in self.weeks
            if floor <= (w.get("scrape_timestamp") or "") < before
            for p in w.get("picks", [])
            if p.get("kind") in kinds
        }

    def featured(self, before: str, weeks: int = 26) -> dict[str, dict]:
        """Repos picked (and not hidden) in the ``weeks`` before ``before``, newest pick first:
        URL -> ``{"week_of", "kind", "summary"}``. Follow-ups and new bodies are left out."""
        when = datetime.fromisoformat(before.replace("Z", "+00:00"))
        floor = (when - timedelta(weeks=weeks)).isoformat()
        out: dict[str, dict] = {}
        for w in self.weeks:  # newest first
            if not floor <= (w.get("scrape_timestamp") or "") < before:
                continue
            for p in w.get("picks", []):
                if p.get("hidden") or p.get("kind") not in ("new", "rising", "reused"):
                    continue
                out.setdefault(p["key"], {"week_of": w.get("week_of"), "kind": p["kind"],
                                          "summary": p.get("summary", "")})
        return out

    @staticmethod
    def sent_to(entry: dict, key: str) -> set[str]:
        """Networks this post already went out on (failed attempts do not count)."""
        sent = (entry.get("posts", {}).get(key) or {}).get("sent") or {}
        return {name for name, v in sent.items() if not str(v).startswith("FAILED")}

    @staticmethod
    def record(entry: dict, key: str, kind: str, text: str, sent: dict, at: str = "") -> None:
        previous = (entry.setdefault("posts", {}).get(key) or {}).get("sent") or {}
        merged = {**previous, **{k: v for k, v in sent.items()
                                 if not str(v).startswith("FAILED") or k not in previous}}
        entry["posts"][key] = {"kind": kind, "text": text, "sent": merged, "posted_at": at or _now()}
