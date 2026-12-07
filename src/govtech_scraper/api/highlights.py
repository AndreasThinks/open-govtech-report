"""The weekly "Worth a look" picks, read from the social bot's highlights ledger.

The ledger is one small JSON file that the Social posts workflow writes to the repository's
``highlights`` branch each week (``social/ledger.py``). The site reads it over HTTPS rather than
from the database, because the picks are made after the weekly scrape is published and the
database the site serves is pinned to a dataset commit.

Reads are cached for ``ttl`` seconds and refreshed in the background, so a slow or failed fetch
never holds up a page: the last good copy is served, or an empty list when there has never been
one. No credentials are used.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable

logger = logging.getLogger(__name__)

DEFAULT_URL = (
    "https://raw.githubusercontent.com/AndreasThinks/open-govtech-report/highlights/highlights.json"
)
MAX_BYTES = 4 * 1024 * 1024
PUBLIC_PICK_FIELDS = (
    "id", "kind", "title", "country", "description", "summary", "url", "source_url", "stars",
    "language", "created_at", "evidence",
)
KIND_LABELS = {
    "new": "New idea",
    "rising": "Rising",
    "reused": "Reused",
    "new_body": "New government body",
    "followup": "Update",
}


def fetch_url(url: str, timeout: float = 8.0) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "open-govtech-index"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:  # no ledger yet: the first weekly run has not happened
            return {"weeks": []}
        raise
    if len(body) > MAX_BYTES:
        raise ValueError("highlights file is too large")
    return json.loads(body)


def public_view(ledger: dict) -> dict:
    """Weeks newest first, hidden picks and post records left out."""
    weeks = []
    for week in ledger.get("weeks") or []:
        picks = [
            {**{k: p.get(k) for k in PUBLIC_PICK_FIELDS}, "label": KIND_LABELS.get(p.get("kind"), "")}
            for p in week.get("picks") or []
            if isinstance(p, dict) and not p.get("hidden") and p.get("url")
        ]
        if picks:
            weeks.append({"week_of": week.get("week_of"), "method": week.get("method"), "picks": picks})
    weeks.sort(key=lambda w: w["week_of"] or "", reverse=True)
    return {"weeks": weeks}


class Highlights:
    def __init__(self, url: str | None = None, *, ttl: float = 900,
                 fetch: Callable[[str], dict] | None = None):
        self.url = url or os.getenv("GOVTECH_HIGHLIGHTS_URL", DEFAULT_URL)
        self.ttl = ttl
        self._fetch = fetch or fetch_url
        self._data: dict | None = None
        self._at = 0.0
        self._lock = threading.Lock()
        self._refreshing = False

    def _refresh(self) -> None:
        try:
            data = public_view(self._fetch(self.url))
            with self._lock:
                self._data, self._at = data, time.monotonic()
        except Exception as exc:  # noqa: BLE001 - keep serving the last good copy
            logger.warning("highlights fetch failed: %s: %s", type(exc).__name__, str(exc)[:200])
            with self._lock:
                self._at = time.monotonic()  # retry after the ttl, not on every request
        finally:
            self._refreshing = False

    def get(self) -> dict:
        with self._lock:
            first = self._at == 0.0
            due = time.monotonic() - self._at >= self.ttl
            start = due and not first and not self._refreshing
            if start:
                self._refreshing = True
        if first:
            self._refresh()  # the very first request waits once, briefly
        elif start:
            threading.Thread(target=self._refresh, daemon=True).start()
        data = self._data
        return {"available": data is not None, **(data or {"weeks": []})}

    def latest(self) -> dict | None:
        weeks = self.get()["weeks"]
        return weeks[0] if weeks else None
